"""STAGE 1: find every company hiring for your titles, qualify them, find decision makers.

    python radar.py                 # uses config.yaml
    python radar.py --days 2        # daily run: last 48h (overlap is free: seen jobs are skipped)
    python radar.py --max-companies 20   # cap for a cheap test run (0 = no cap)

Emails are NOT looked up here. Tick "Find email" on rows you want, then run enrich.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
import time
from dataclasses import asdict
from datetime import date

from radar import config, contacts, qualify, scoring, seen
from radar.models import Company, Contact, Job, company_key
from radar.search import CALLS
from radar.sources import ats, linkedin, linkedin_apify, yc
from radar.store import open_store

log = logging.getLogger("radar")


def parse_args():
    p = argparse.ArgumentParser(description="Stage 1: find hiring companies and decision makers.")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--days", type=int, help="Override posted_within_days from config.yaml")
    p.add_argument("--max-companies", type=int, default=0,
                   help="Quick test: 1 LinkedIn page per title, no ATS, stop after N new companies (0 = full run)")
    p.add_argument("--reuse-apify", action="store_true",
                   help="Re-use today's Apify download even if titles/cities changed ($0). Jobs are re-filtered.")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


def gather(s, days: int, quick: bool = False, seen_jobs: dict | None = None) -> dict[str, Company]:
    """Run every enabled source and merge jobs into one Company per key.
    quick=True (test runs): first LinkedIn page per title only, and skip the ATS source."""
    seen_jobs = seen_jobs if seen_jobs is not None else {}
    found: list[tuple[dict, object]] = []
    if s.sources.get("linkedin"):
        mode = s.raw.get("linkedin_mode", "apify")
        terms = s.search_terms_for(days)
        places = s.locations
        log.info("LinkedIn jobs via %s: %d titles as %d search(es) x %d place(s) (%s), last %d day(s)%s", mode,
                 len(s.titles), len(terms), len(places), " | ".join(places), days,
                 " (quick: 25 per search)" if quick else "")
        if len(terms) == 1 and len(s.titles) > 1:
            log.info("  Boolean search: %s", terms[0][:150] + ("..." if len(terms[0]) > 150 else ""))
        if mode == "apify":
            try:
                found += linkedin_apify.collect(terms, places, days, s.apify_token,
                                                s.raw.get("apify_actor", linkedin_apify.DEFAULT_ACTOR),
                                                per_title=25 if quick else s.raw.get("apify_max_per_title"),
                                                details=bool(s.raw.get("apify_company_details", True)))
            except linkedin_apify.ApifyUnavailable as exc:
                found += exc.partial
                if s.raw.get("linkedin_fallback", "guest") != "guest":
                    raise SystemExit(f"Apify unavailable: {exc}")
                log.warning("  Apify unavailable (%s). Kept its %d jobs. Free LinkedIn mode fetches the rest.",
                            str(exc)[:160], len(exc.partial))
                mode = "guest"
        if mode != "apify":
            have = set(seen_jobs) | {seen.job_key(j) for _, j in found}     # earlier runs + Apify's half run
            for place in places:
                cap = 25 if quick else min(linkedin.LINKEDIN_CAP, 10 * int(s.raw.get("free_max_pages", 30)))
                got = linkedin.collect(terms, place, days, max_results=cap, already_seen=have)
                have |= {seen.job_key(j) for _, j in got}
                found += got
                if linkedin.blocked():
                    break
    if s.sources.get("ats") and not quick:
        log.info("Lever / Greenhouse / Ashby")
        found += ats.collect(s.titles, s.place_words, s.serper_key, s.exclude_companies, days=days,
                             country=s.location)

    # LinkedIn also matches words inside job DESCRIPTIONS ("...work with our SDR team..."), which brings in
    # unrelated jobs. Keep only jobs whose TITLE contains one of your titles.
    if s.raw.get("title_must_match", True):
        before = len(found)
        dropped = Counter(j.title.strip() for i, j in found if not ats.title_matches(j.title, s.titles))
        found = [(i, j) for i, j in found if ats.title_matches(j.title, s.titles)]
        if dropped:
            log.info("  %d of %d jobs dropped: title doesn't contain any of your job titles", before - len(found), before)
            log.info("  Most common dropped titles: %s",
                     ", ".join(f"{t} ({n})" for t, n in dropped.most_common(8)))

    # Never handle the same job twice, whichever mode fetched it before (Apify or free).
    today = date.today().isoformat()
    before = len(found)
    fresh, this_run = [], set()
    for info, job in found:                    # also drops the same job found via two cities / sources
        k = seen.job_key(job)
        if k not in seen_jobs and k not in this_run:
            this_run.add(k)
            fresh.append((info, job))
    for _, job in found:
        seen_jobs.setdefault(seen.job_key(job), today)
    if before - len(fresh):
        log.info("  %d of %d jobs were already fetched in earlier runs: skipped", before - len(fresh), before)
    found = fresh

    companies: dict[str, Company] = {}
    for info, job in found:
        c = companies.setdefault(company_key(info["name"]), Company(name=info["name"]))
        c.jobs.append(job)
        c.linkedin_url = c.linkedin_url or info.get("linkedin_url", "")
        c.description = c.description or info.get("description", "")
        c.website = c.website or info.get("website", "")
        c.size = c.size if c.size is not None else info.get("size")
        if not c.poster and info.get("poster_name"):
            c.poster = Contact(name=info["poster_name"], title=info.get("poster_title", ""),
                               linkedin=info.get("poster_url", ""), persona="job poster")
    if s.sources.get("yc"):
        for c in yc.collect(s.place_words, s.size_min, s.size_max):
            companies.setdefault(c.key, c)

    return {k: c for k, c in companies.items()
            if k and not any(x in c.name.lower() for x in s.exclude_companies)}


def describe(c: Company, s) -> None:
    """Get text for the LLM: newest LinkedIn job description, else the homepage."""
    li_jobs = sorted((j for j in c.jobs if j.job_id), key=lambda j: j.posted, reverse=True)
    if li_jobs and not c.description:          # Apify may already have given us the description
        c.description = linkedin.job_description(li_jobs[0].job_id)
    if not c.description:
        c.website = c.website or qualify.find_website(c.name, s.serper_key)
        c.description = qualify.homepage_text(c.website)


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
        "Source": ", ".join(sorted({j.source for j in c.jobs if j.source})) or "yc",
        "Sells to": c.sells_to, "Where I can help": c.where_we_help, "Signal": c.signal,
        "Newest post": c.newest_post, "Job links": "\n".join(j.url for j in c.jobs[:3]),
        "Why they fit": c.fit_reason,
        "Primary name": p.name if p else "", "Primary title": p.title if p else "",
        "Primary LinkedIn": p.linkedin if p else "",
        "Backup name": b.name if b else "", "Backup title": b.title if b else "",
        "Backup LinkedIn": b.linkedin if b else "",
        "Job poster name": c.poster.name if c.poster else "", "Job poster title": c.poster.title if c.poster else "",
        "Job poster LinkedIn": c.poster.linkedin if c.poster else "",
        "Opener": opener(c), "Find email": "FALSE", "Status": "New",
    }


BATCH = 20                                   # save to the sheet every 20 companies


def process(batch: list[Company], s) -> tuple[list[Company], list[tuple[Company, str]], list[Company]]:
    """Qualify -> score -> find people for one batch. Returns (leads, skipped, left_for_next_run)."""
    keep, skipped = [], []
    for n, c in enumerate(batch):
        if c.size is not None and not (s.size_min <= c.size <= s.size_max):
            skipped.append((c, f"size {c.size} outside {s.size_min}-{s.size_max}"))   # no AI call wasted
            log.info("  %-30s skipped: %d employees", c.name[:30], c.size)
            continue
        describe(c, s)
        verdict = qualify.ask_llm(c, s)
        if qualify.out_of_quota():
            left = batch[n:]
            return find_people(keep, s, skipped), skipped, left
        qualify.apply_verdict(c, verdict)
        c.intent = scoring.intent_score(c)
        c.fit = scoring.fit_score(c, s.size_min, s.size_max)
        if c.is_staffing:
            skipped.append((c, "staffing / recruitment / BPO"))
        elif c.is_consumer:
            skipped.append((c, f"sells to consumers ({c.category})"))
        elif c.gtm_fit is not None and c.gtm_fit < s.min_gtm_fit:
            skipped.append((c, f"low GTM fit {c.gtm_fit}/10: {c.fit_reason}"))
        elif c.intent + c.fit + 20 < s.min_score:            # can't pass even with perfect reach
            skipped.append((c, "low intent + fit"))
        else:
            keep.append(c)
        log.info("  %-30s gtm %s  intent %2d  fit %2d  %s", c.name[:30],
                 "-" if c.gtm_fit is None else c.gtm_fit, c.intent, c.fit, c.what_they_do[:50])
    return find_people(keep, s, skipped), skipped, []


def find_people(keep: list[Company], s, skipped: list) -> list[Company]:
    """Decision makers (persona waterfall), only for companies still in the running."""
    leads = []
    for c in keep:
        contacts.find_contacts(c, s.raw, s.serper_key)
        c.reach = scoring.reach_score(c)
        if c.score >= s.min_score:
            leads.append(c)
        else:
            skipped.append((c, "low score"))
        log.info("  %-30s %3d/100  %s", c.name[:30], c.score,
                 f"{c.primary.name} ({c.primary.title})" if c.primary else "no contact found")
    return leads


def save(store, leads: list[Company], skipped: list[tuple[Company, str]]) -> None:
    """New rows only. Skipped companies are remembered so we never pay to re-check them."""
    leads.sort(key=lambda c: -c.score)
    store.append([to_row(c) for c in leads])
    store.skip([{"Key": c.key, "Date": date.today().isoformat(), "Company": c.name, "Score": c.score,
                 "Reason": why} for c, why in skipped])


def to_pending(c: Company) -> dict:
    return {"name": c.name, "linkedin_url": c.linkedin_url, "description": c.description[:3000],
            "website": c.website, "size": c.size, "jobs": [asdict(j) for j in c.jobs],
            "poster": asdict(c.poster) if c.poster else None}


def from_pending(d: dict) -> Company:
    c = Company(name=d["name"], linkedin_url=d.get("linkedin_url", ""), description=d.get("description", ""),
                website=d.get("website", ""), size=d.get("size"))
    c.jobs = [Job(**j) for j in d.get("jobs", [])]
    if d.get("poster"):
        c.poster = Contact(**d["poster"])
    return c


def main() -> int:
    a = parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    s = config.load(a.config)
    days = a.days or s.posted_within_days
    started = time.time()
    store = open_store(s)

    # 1. Collect + dedupe against everything we've ever stored
    log.info("STEP 1/4  Collecting jobs")
    linkedin_apify.REUSE_LATEST_TODAY["on"] = a.reuse_apify
    seen_jobs = store.seen_jobs()                # every job id fetched before, by any run (Apify or free)
    known_jobs = set(seen_jobs)
    companies = gather(s, days, quick=bool(a.max_companies), seen_jobs=seen_jobs)
    waiting = {c.key: c for c in map(from_pending, store.pending())}
    for k, c in waiting.items():                 # companies parked last time because the AI ran out
        companies.setdefault(k, c)
    known = store.keys()
    new = [c for k, c in companies.items() if k not in known]
    log.info("  %d companies hiring (%d from the waiting list), %d already in your sheet, %d new",
             len(companies), len(waiting), len(companies) - len(new), len(new))
    if a.max_companies:
        new = new[:a.max_companies]

    # 2-4 in batches, saving after each batch, so a crash or Ctrl+C loses at most one batch.
    total_leads = total_skipped = 0
    parked: list[Company] = []
    for i in range(0, len(new), BATCH):
        batch = new[i:i + BATCH]
        log.info("BATCH %d-%d of %d", i + 1, i + len(batch), len(new))
        leads, skipped, left = process(batch, s)
        save(store, leads, skipped)
        total_leads += len(leads)
        total_skipped += len(skipped)
        if left:                                  # AI used up: park this batch's rest + everything after it
            parked = left + new[i + BATCH:]
            break
    if parked or not a.max_companies:            # test runs don't clear the waiting list
        store.set_pending([to_pending(c) for c in parked])
    if not a.max_companies:                      # test runs only look at a few companies: don't mark the rest as done
        store.add_seen_jobs({k: v for k, v in seen_jobs.items() if k not in known_jobs})
    if parked:
        log.warning("%d companies are waiting for the AI. They'll be checked first on your next run.",
                    len(parked))

    log.info("Done in %.0fs. %d new leads, %d skipped, %d waiting. Serper credits used: %d",
             time.time() - started, total_leads, total_skipped, len(parked), CALLS["count"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
