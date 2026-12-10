"""STAGE 2: find emails, only for rows where you ticked "Find email".

    python enrich.py

For each ticked row with an empty Email:
  1. find the company website/domain if missing (1 Google search)
  2. run the email waterfall for the Primary contact (see radar/emails.py)
  3. if nothing found, try the Backup contact, then the Job poster
  4. write Email, Email for, Email source, Email confidence, and untick the box
"""

from __future__ import annotations

import argparse
import logging
import sys

from radar import config, emails, qualify
from radar.search import CALLS
from radar.store import open_store

log = logging.getLogger("enrich")


def main() -> int:
    p = argparse.ArgumentParser(description="Stage 2: email waterfall for ticked rows.")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    s = config.load(a.config)
    store = open_store(s)

    todo = store.rows_to_enrich()
    log.info("%d row(s) ticked for email lookup", len(todo))
    found = 0
    for ref, row in todo:
        website = row.get("Website") or qualify.find_website(row["Company"], s.serper_key)
        domain = website.split("//")[-1].split("/")[0].lower().removeprefix("www.") if website else ""

        result, who = emails.EmailResult(), ""
        for label in ("Primary", "Backup", "Job poster"):
            name = row.get(f"{label} name", "")
            if not name:
                continue
            result = emails.find_email(name, domain, s)
            who = f"{name} ({label.lower()})"
            if result.email:
                break

        found += bool(result.email)
        store.update(ref, {"Website": website, "Email": result.email, "Email for": who if result.email else "",
                           "Email source": result.source, "Email confidence": result.confidence,
                           "Find email": "FALSE"})
        log.info("  %-28s %-34s %s", row["Company"][:28], result.email or "-", result.confidence)

    log.info("Done. %d/%d emails found. Serper credits used: %d", found, len(todo), CALLS["count"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
