"""Memory of every job we've already fetched, so no run handles the same job twice.

Apify and the free LinkedIn mode share this list. Stored in output/seen_jobs.json as {job_id: first_seen_date}.
Jobs older than KEEP_DAYS are forgotten (they're gone from LinkedIn by then anyway), so the file stays small.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta

log = logging.getLogger(__name__)

PATH = os.path.join("output", "seen_jobs.json")
KEEP_DAYS = 60


def load(path: str | None = None) -> dict[str, str]:
    path = path or PATH
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(seen: dict[str, str], path: str | None = None) -> None:
    path = path or PATH
    cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
    fresh = {k: v for k, v in seen.items() if v >= cutoff}
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
    except OSError as exc:
        log.warning("Could not save the seen-jobs list: %s", exc)


def job_key(job) -> str:
    return job.job_id or job.url
