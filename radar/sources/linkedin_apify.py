"""LinkedIn jobs through an Apify actor: same public data as linkedin.py, but Apify runs it
in parallel on its own proxies, so a big search takes minutes instead of an hour.

How the Apify API is used (docs: https://docs.apify.com/api/v2):
  1. POST /v2/acts/<actor>/runs            start the actor with our input (titles, location, date filter)
  2. GET  /v2/actor-runs/<run id>          poll every 10s until status is SUCCEEDED (or failed)
  3. GET  /v2/datasets/<dataset id>/items  download the results as JSON

Works with two public actors (pick in config.yaml -> apify_actor):
  leadharbor/linkedin-jobs-scraper  (default)  ~$1 per 1,000 jobs, +$1/1,000 if details are fetched
  fetch_cat/linkedin-jobs-scraper              from ~$0.25 per 1,000 jobs
Check the actor's Pricing tab on apify.com before big runs; prices change.
"""

from __future__ import annotations

import logging
import time

import requests

from ..http import SESSION, TIMEOUT
from ..models import Job

log = logging.getLogger(__name__)

API = "https://api.apify.com/v2"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 30 * 60


def build_input(actor: str, titles: list[str], location: str, days: int, per_title: int, details: bool) -> dict:
    """Each actor names its fields differently; translate our settings into the actor's input."""
    if "fetch_cat" in actor:
        posted = "past24h" if days <= 1 else "pastWeek" if days <= 7 else "pastMonth" if days <= 31 else "any"
        return {"keywords": titles, "location": location, "datePosted": posted,
                "maxItems": per_title * len(titles), "includeDetails": details}
    posted = "day" if days <= 1 else "week" if days <= 7 else "month" if days <= 31 else "any"
    return {"keywords": titles, "location": location, "datePosted": posted,
            "maxJobsPerKeyword": min(per_title, 1000), "fetchDetails": details}


def to_job(item: dict) -> tuple[dict, Job] | None:
    """Map one result row (either actor's field names) to our (company_info, Job)."""
    company = item.get("companyName") or item.get("company") or ""
    title = item.get("title") or ""
    if not company or not title:
        return None
    job = Job(
        title=title,
        location=item.get("location") or "",
        url=(item.get("url") or item.get("jobUrl") or "").split("?")[0],
        posted=str(item.get("postedAt") or "")[:10],
        source="linkedin",
        job_id=str(item.get("jobId") or ""),
    )
    info = {"name": company, "linkedin_url": (item.get("companyUrl") or "").split("?")[0],
            "description": item.get("description") or ""}
    return info, job


def _request(method: str, path: str, token: str, **kwargs):
    resp = SESSION.request(method, f"{API}{path}", timeout=TIMEOUT,
                           headers={"Authorization": f"Bearer {token}"}, **kwargs)
    resp.raise_for_status()
    return resp.json()


def collect(titles: list[str], location: str, days: int, token: str, actor: str,
            per_title: int = 1000, details: bool = False) -> list[tuple[dict, Job]]:
    if not token:
        raise SystemExit("APIFY_TOKEN is missing in .env (needed because linkedin_mode is 'apify').")
    actor_path = actor.replace("/", "~")
    payload = build_input(actor, titles, location, days, per_title, details)
    try:
        run = _request("POST", f"/acts/{actor_path}/runs", token, json=payload)["data"]
        log.info("  Apify run started (%s), %d titles, up to %d jobs each", actor, len(titles), per_title)
        waited = 0
        while run["status"] in ("READY", "RUNNING") and waited < MAX_WAIT_SECONDS:
            time.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
            run = _request("GET", f"/actor-runs/{run['id']}", token)["data"]
        if run["status"] != "SUCCEEDED":
            log.warning("  Apify run ended with status %s. Using whatever rows it saved.", run["status"])
        items = _request("GET", f"/datasets/{run['defaultDatasetId']}/items", token,
                         params={"clean": "true", "format": "json"})
    except (requests.RequestException, KeyError, ValueError) as exc:
        log.error("  Apify failed: %s", exc)
        return []

    out, seen = [], set()
    for item in items if isinstance(items, list) else []:
        mapped = to_job(item)
        if not mapped:
            continue
        key = mapped[1].job_id or mapped[1].url
        if key in seen:
            continue
        seen.add(key)
        out.append(mapped)
    log.info("  Apify returned %d unique jobs in %ds", len(out), waited)
    return out
