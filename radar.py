"""Find every company hiring for your job titles, check they fit your offer, find the right person, log them in a Sheet.

    python radar.py                      # uses config.yaml
    python radar.py --days 2             # daily run: jobs from the last 48h (companies already in the Sheet are skipped)
    python radar.py --max-companies 20   # cheap test run: 25 jobs per search, stop after 20 new companies

Exit code 0 = everything worked. Exit code 1 = something failed (Apify down, AI key rejected...). The leads that
could be processed are still saved. On GitHub the run turns red and GitHub emails you.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections import Counter
from datetime import date

from radar import config, contacts, jobs, qualify, scoring
from radar.apify import ApifyError
from radar.models import Company, Contact, company_key
from radar.search import CALLS
from radar.store import open_store

log = logging.getLogger("radar")

BATCH = 20                                   # save to the Sheet every 20 companies


def parse_args():
    p = argparse.ArgumentParser(description="Find hiring companies that fit your offer, and who to contact.")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--days", type=int, help="Override posted_within_days from config.yaml")
    p.add_argument("--max-companies", type=int, default=0,
                   help="Cheap test: 25 jobs per search, stop after N new companies (0 = full run)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


def gather(s, days: int, quick: bool = False) -> tuple[dict[str, Company], list[str]]:
    """Search LinkedIn (through Apify) and merge the jobs into one Company per key. Returns (companies, errors)."""
    errors: list[str] = []
    terms = s.search_terms_for(days)
    log.info("LinkedIn jobs: %d titles as %d search(es) x %d place(s) (%s), last %d day(s)", len(s.titles),
             len(terms), len(s.locations), " | ".join(s.locations), days)
    try:
        found = jobs.collect(terms, s.locations, days, s.apify_token,
                             per_title=25 if quick else s.raw.get("apify_max_per_title"),
                             details=bool(s.raw.get("apify_company_details", True)))
    except ApifyError as exc:
        found = exc.partial                  # rows Apify did return before failing: still use them
        errors.append(f"Apify failed: {exc}")
        log.error("Apify failed: %s. Using the %d jobs it returned, then this run will exit with an error.",
                  str(exc)[:200], len(found))

    # LinkedIn also matches words inside job DESCRIPTIONS, which brings in unrelated jobs. Free title check first;
    # the AI reads the description later.
    before = len(found)
    dropped = Counter(j.title.strip() for _, j in found if not s.title_ok(j.title))
    found = [(i, j) for i, j in found if s.title_ok(j.title)]
    if dropped:
        log.info("  %d of %d jobs dropped: title doesn't match your titles", before - len(found), before)
        log.info("  Most common dropped titles: %s", ", ".join(f"{t} ({n})" for t, n in dropped.most_common(8)))

    companies: dict[str, Company] = {}
    for info, job in found:
        c = companies.setdefault(company_key(info["name"]), Company(name=info["name"]))
        c.jobs.append(job)
        c.linkedin_url = c.linkedin_url or info.get("linkedin_url", "")
        c.description = c.description or info.get("description", "")
        c.about = c.about or info.get("about", "")
        c.industries = c.industries or info.get("industries", "")
        c.website = c.website or info.get("website", "")
        c.size = c.size if c.size is not None else info.get("size")
        if not c.poster and info.get("poster_name"):
            c.poster = Contact(name=info["poster_name"], title=info.get("poster_title", ""),
                               linkedin=info.get("poster_url", ""), persona="job poster")
    companies = {k: c for k, c in companies.items()
                 if k and not any(x in c.name.lower() for x in s.exclude_companies)}
    return companies, errors


def opener(c: Company) -> str:
    """Plain template first line. No AI, no em-dashes."""
    n = len(c.jobs)
    if not n:
        return f"Saw {c.name} is hiring right now..."
    return f"Saw {c.name} is hiring {n} {'person' if n == 1 else 'people'} for {c.jobs[0].title}..."


def to_row(c: Company) -> dict:
    p, b = c.primary, c.backup
    return {
        "Key": c.key, "First seen": date.today().isoformat(), "Score": c.score, "Intent": c.intent,
        "Fit": c.fit, "Reach": c.reach, "Company": c.name, "Company LinkedIn": c.linkedin_url,
        "Website": c.website, "Size": c.size or "", "What they do": c.what_they_do,
        "Category": c.category, "GTM fit": "" if c.gtm_fit is None else c.gtm_fit,
        "Source": ", ".join(sorted({j.source for j in c.jobs if j.source})),
        "Sells to": c.sells_to, "Where I can help": c.where_we_help, "Signal": c.signal,
        "Newest post": c.newest_post, "Job links": "\n".join(j.url for j in c.jobs[:3]),
        "Why they fit": c.fit_reason,
        "Primary name": p.name if p else "", "Primary title": p.title if p else "",
        "Primary LinkedIn": p.linkedin if p else "",
        "Backup name": b.name if b else "", "Backup title": b.title if b else "",
        "Backup LinkedIn": b.linkedin if b else "",
        "Job poster name": c.poster.name if c.poster else "", "Job poster title": c.poster.title if c.poster else "",
        "Job poster LinkedIn": c.poster.linkedin if c.poster else "",
        "Opener": opener(c), "Status": "New",
    }


def process(batch: list[Company], s) -> tuple[list[Company], list[tuple[Company, str]], str]:
    """Qualify -> score -> find people for one batch.
    Returns (leads, skipped, stop_reason). stop_reason is set when the AI became unusable (bad key, no credit):
    the companies not yet judged are NOT recorded anywhere, so the next run tries them again."""
    keep: list[Company] = []
    skipped: list[tuple[Company, str]] = []
    stop = ""
    for c in batch:
        if c.size is not None and not (s.size_min <= c.size <= s.size_max):
            skipped.append((c, f"size {c.size} outside {s.size_min}-{s.size_max}"))     # no AI call wasted
            continue
        qualify.describe(c, s.serper_key)
        if not qualify.build_text(c):
            skipped.append((c, "no text to judge (no job post, About text or website)"))
            continue
        try:
            verdict = qualify.classify(c, s)
        except qualify.LLMUnavailable as exc:
            stop = str(exc)
            break
        if not verdict:                       # this one call failed: leave the company alone, retry next run
            log.warning("  %-30s AI gave no answer: will be tried again next run", c.name[:30])
            continue
        qualify.apply_verdict(c, verdict)
        c.intent = scoring.intent_score(c)
        c.fit = scoring.fit_score(c, s.size_min, s.size_max)
        if c.skip:
            skipped.append((c, c.skip_reason or "matches one of your skip_if rules"))
        elif c.role_match is False:
            skipped.append((c, f"job isn't the kind of role you track ({c.jobs[0].title if c.jobs else '?'})"))
        elif c.gtm_fit is None or c.gtm_fit < s.min_gtm_fit:
            skipped.append((c, f"low fit {c.gtm_fit}/10: {c.fit_reason}"))
        elif c.intent + c.fit + 20 < s.min_score:            # can't pass even with a perfect contact
            skipped.append((c, "low intent + fit"))
        else:
            keep.append(c)
        log.info("  %-30s fit %s  intent %2d  %s", c.name[:30], "-" if c.gtm_fit is None else c.gtm_fit,
                 c.intent, c.what_they_do[:50])
    contacts.find_contacts(keep, s)
    for c in keep:
        c.reach = scoring.reach_score(c, s.reach_points)
        log.info("  %-30s %3d/100  %s", c.name[:30], c.score,
                 f"{c.primary.name} ({c.primary.title})" if c.primary else "no contact found")
    return keep, skipped, stop


def save(store, leads: list[Company], skipped: list[tuple[Company, str]]) -> None:
    """New rows only. Skipped companies are remembered so we never pay to re-check them."""
    leads.sort(key=lambda c: -c.score)
    store.append([to_row(c) for c in leads])
    store.skip([{"Key": c.key, "Date": date.today().isoformat(), "Company": c.name, "Score": c.score,
                 "Reason": why} for c, why in skipped])


def main() -> int:
    a = parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    s = config.load(a.config)
    days = a.days or s.posted_within_days
    started = time.time()
    store = open_store(s)

    log.info("STEP 1/3  Collecting jobs")
    companies, errors = gather(s, days, quick=bool(a.max_companies))
    known = store.keys()                         # everything ever saved or skipped
    new = [c for k, c in companies.items() if k not in known]
    log.info("  %d companies hiring, %d already known, %d new", len(companies), len(companies) - len(new), len(new))
    if a.max_companies:
        new = new[:a.max_companies]

    log.info("STEP 2/3  Qualifying and finding people, saving every %d companies", BATCH)
    total_leads = total_skipped = 0
    for i in range(0, len(new), BATCH):
        batch = new[i:i + BATCH]
        log.info("BATCH %d-%d of %d", i + 1, i + len(batch), len(new))
        leads, skipped, stop = process(batch, s)
        save(store, leads, skipped)
        total_leads += len(leads)
        total_skipped += len(skipped)
        if stop:
            errors.append(f"AI unavailable: {stop}")
            log.error("AI unavailable: %s. Stopping. Companies not yet judged will be tried again next run.", stop)
            break

    log.info("STEP 3/3  Done in %.0fs. %d new leads, %d skipped. Serper credits used: %d",
             time.time() - started, total_leads, total_skipped, CALLS["count"])
    if errors:
        for e in errors:
            log.error("PROBLEM: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
