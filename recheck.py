"""RECHECK old leads with today's rules (title filter + AI 0-10 GTM fit + min score).

    python recheck.py

Only rows with an empty "GTM fit" are rechecked (they were scored by the old yes/no check).
For each one:
  1. Job title check: if none of its job titles is in your config.yaml titles -> Skipped.
  2. Text for the AI: the job description from your saved Apify downloads (free), else LinkedIn, else homepage.
  3. One AI call (same prompt as radar.py) -> GTM fit, category, what they do, ...
  4. New Fit and Score (Intent and Reach stay as they were).
     Staffing / consumer / GTM fit below min_gtm_fit / score below min_score -> moved to the Skipped tab.
     Everyone else stays in Leads, with the new columns filled in.

    python recheck.py --restore

First brings back every company the last recheck skipped ONLY for "job title not in your list"
(from the backup files in output/), then rechecks them with your current titles. Use it after adding
titles back to config.yaml.

Before changing anything it saves a backup of the whole Leads tab to output/leads_backup_<time>.csv.
Nothing is written until every row is checked, so stopping half-way (Ctrl+C) changes nothing.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import logging
import os
import re
import sys
from datetime import date, datetime

from radar import config, qualify, scoring
from radar.models import Company, Job, company_key
from radar.sources import ats, linkedin_apify
from radar.store import COLUMNS, open_store

log = logging.getLogger("recheck")


def load_apify_descriptions() -> dict[str, str]:
    """company key -> a job description, from every saved Apify download on this laptop."""
    out: dict[str, str] = {}
    for path in glob.glob(os.path.join(linkedin_apify.CACHE_DIR, "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                items = json.load(f)
        except (OSError, ValueError):
            continue
        for item in items if isinstance(items, list) else []:
            mapped = linkedin_apify.to_job(item)
            if mapped and mapped[0].get("description"):
                out.setdefault(company_key(mapped[0]["name"]), mapped[0]["description"])
    return out


def titles_from_signal(signal: str) -> tuple[int, list[str]]:
    """'Hiring 3: BDR, SDR ...' -> (3, ['BDR', 'SDR'])."""
    m = re.match(r"Hiring (\d+):\s*(.*)", signal or "")
    if not m:
        return 0, []
    titles = [t.strip() for t in m.group(2).replace("...", "").split(",") if t.strip()]
    return int(m.group(1)), titles


def as_int(value, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except ValueError:
        return default


def to_company(row: dict) -> Company:
    n, titles = titles_from_signal(row.get("Signal", ""))
    ids = re.findall(r"(\d{8,})", row.get("Job links", ""))
    jobs = [Job(title=titles[i % len(titles)], location="", url="", posted=row.get("Newest post", ""),
                job_id=ids[i] if i < len(ids) else "") for i in range(n)] if titles else []
    size = as_int(row.get("Size"), -1)
    return Company(name=row.get("Company", ""), jobs=jobs, website=row.get("Website", ""),
                   linkedin_url=row.get("Company LinkedIn", ""), size=size if size >= 0 else None)


def check(row: dict, s, descriptions: dict[str, str]) -> tuple[str, dict]:
    """Returns (reason_to_skip or "", updated row). Raises StopIteration when the AI is out of credit."""
    c = to_company(row)
    _, titles = titles_from_signal(row.get("Signal", ""))
    if titles and not any(s.title_ok(t) for t in titles):
        return f"job title not in your list ({titles[0]})", row
    if c.size is not None and not (s.size_min <= c.size <= s.size_max):
        return f"size {c.size} outside {s.size_min}-{s.size_max}", row

    c.description = descriptions.get(c.key, "")
    if not c.description:
        qualify.describe(c, s)                  # LinkedIn description, else homepage
    verdict = qualify.ask_llm(c, s)
    if qualify.out_of_quota():
        raise StopIteration
    if not verdict:
        return "", row                          # AI failed for this one: leave the row as it was
    qualify.apply_verdict(c, verdict)
    c.fit = scoring.fit_score(c, s.size_min, s.size_max)
    intent, reach = as_int(row.get("Intent")), as_int(row.get("Reach"))
    score = intent + c.fit + reach
    new = dict(row)
    new.update({"GTM fit": "" if c.gtm_fit is None else c.gtm_fit, "Category": c.category, "Fit": c.fit,
                "Score": score, "What they do": c.what_they_do, "Sells to": c.sells_to,
                "Where I can help": c.where_we_help, "Why they fit": c.fit_reason,
                "Size": row.get("Size") or (c.size or "")})
    if c.is_staffing:
        return "staffing / recruitment / BPO", new
    if c.is_consumer:
        return f"sells to consumers ({c.category})", new
    if c.sales_role is False:
        return f"job isn't an outbound sales role ({titles[0] if titles else '?'})", new
    if c.gtm_fit is not None and c.gtm_fit < s.min_gtm_fit:
        return f"low GTM fit {c.gtm_fit}/10: {c.fit_reason}", new
    if score < s.min_score:
        return "low score", new
    return "", new


def backup(rows: list[dict]) -> str:
    os.makedirs("output", exist_ok=True)
    path = os.path.join("output", f"leads_backup_{datetime.now():%Y%m%d_%H%M%S}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


TITLE_SKIP = "job title not in your list"


def restore_title_skips(store, rows: list[dict]) -> tuple[list[dict], set[str]]:
    """Rows to add back to Leads (from backups, newest first) + their keys to take out of Skipped."""
    want = {r.get("Key") for r in store.all_skipped() if str(r.get("Reason", "")).startswith(TITLE_SKIP)}
    have = {r.get("Key") for r in rows}
    found: dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join("output", "leads_backup_*.csv")), reverse=True):
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                k = r.get("Key")
                if k in want and k not in have and k not in found:
                    found[k] = r
    log.info("%d companies were skipped only for their job title; %d found in your backups", len(want), len(found))
    return list(found.values()), set(found)


def main() -> int:
    p = argparse.ArgumentParser(description="Recheck old leads with the new AI fit check.")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--restore", action="store_true",
                   help="First bring back companies skipped only for their job title, then recheck them")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    s = config.load(a.config)
    store = open_store(s)

    rows = store.all_leads()
    backup_path = backup(rows)                 # the sheet exactly as it is now, before any change
    restored_keys: set[str] = set()
    if a.restore:
        restored, restored_keys = restore_title_skips(store, rows)
        rows += restored
    old = [r for r in rows if not str(r.get("GTM fit", "")).strip()]
    log.info("%d leads in your sheet, %d were scored the old way and will be rechecked", len(rows), len(old))
    if not old:
        return 0
    log.info("Backup of the Leads tab saved to %s", backup_path)
    descriptions = load_apify_descriptions()
    log.info("%d job descriptions found in your saved Apify downloads", len(descriptions))

    kept, skipped, checked = [], [], 0
    try:
        for r in rows:
            if str(r.get("GTM fit", "")).strip():
                kept.append(r)
                continue
            why, new = check(r, s, descriptions)
            checked += 1
            log.info("  %-30s %-6s %s", r.get("Company", "")[:30], f"gtm {new.get('GTM fit', '-')}",
                     f"-> Skipped: {why[:70]}" if why else f"kept, score {new.get('Score')}")
            if why:
                skipped.append({"Key": r.get("Key", ""), "Date": date.today().isoformat(),
                                "Company": r.get("Company", ""), "Score": new.get("Score", ""), "Reason": why})
            else:
                kept.append(new)
    except StopIteration:
        log.warning("The AI ran out of credit after %d rows. Saving what's done; the rest stay as they were.", checked)
        done_keys = {x["Key"] for x in skipped} | {k.get("Key") for k in kept}
        kept += [r for r in rows if r.get("Key") not in done_keys]
    except KeyboardInterrupt:
        log.warning("Stopped. Nothing was changed in your sheet.")
        return 1

    store.replace_leads(kept)
    store.remove_skipped(restored_keys)        # taken out first, then re-added below if they fail again
    store.skip(skipped)
    log.info("Done. %d rechecked: %d kept, %d moved to Skipped. Leads tab now has %d rows.",
             checked, checked - len(skipped), len(skipped), len(kept))
    return 0


if __name__ == "__main__":
    sys.exit(main())
