"""Find job posts on LinkedIn through the Apify actor curious_coder/linkedin-jobs-scraper.

Apify scrapes LinkedIn's public job pages on its own proxies, so a big search takes minutes. No LinkedIn login.

What we send: one LinkedIn job-search URL per (title search x city). The date filter lives in the URL
(f_TPR = "posted within N seconds"), and we double-check the date ourselves after the run.
What we use back: id, link, title, location, postedAt, descriptionText, industries, companyName,
companyLinkedinUrl, companyWebsite, companyEmployeesCount, companyDescription, jobPosterName/Title/ProfileUrl.
Price: from about $1 per 1,000 jobs. LinkedIn caps each search at ~1,000 jobs.

Flow: POST /acts/<actor>/runs -> poll /actor-runs/<id> every 10s -> GET /datasets/<id>/items.
If Apify fails we raise ApifyError (with whatever rows it did return in .partial). radar.py processes those
rows and then exits with an error, so the GitHub run turns red and you get an email.
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from urllib.parse import urlencode

from . import apify
from .apify import ApifyError
from .models import Job

log = logging.getLogger(__name__)

ACTOR = "curious_coder/linkedin-jobs-scraper"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 40 * 60


def search_url(title: str, location: str, days: int) -> str:
    q = {"keywords": title, "location": location, "f_TPR": f"r{days * 86400}"}
    return "https://www.linkedin.com/jobs/search/?" + urlencode(q)


def build_input(terms: list[str], places: list[str], days: int, per_title: int | None, details: bool = True) -> dict:
    """per_title=None means 'everything LinkedIn returns'. details=True also fetches company size, website, About."""
    body = {"urls": [search_url(t, p, days) for p in places for t in terms], "scrapeCompany": details}
    if per_title:
        body["limitPerSource"] = per_title
    return body


def _first(item: dict, *names):
    for n in names:
        v = item.get(n)
        if v not in (None, "", []):
            return v
    return None


def to_job(item: dict) -> tuple[dict, Job] | None:
    """Map one Apify result row to (company_info, Job). None when the row has no company or title."""
    company = _first(item, "companyName") or ""
    title = _first(item, "title") or ""
    if not company or not title:
        return None
    size = _first(item, "companyEmployeesCount")
    industries = _first(item, "industries") or ""
    job = Job(
        title=title,
        location=_first(item, "location") or "",
        url=str(_first(item, "link", "url") or "").split("?")[0],
        posted=str(_first(item, "postedAt") or "")[:10],
        source="linkedin",
        job_id=str(_first(item, "id") or ""),
    )
    info = {
        "name": company,
        "linkedin_url": str(_first(item, "companyLinkedinUrl") or "").split("?")[0],
        "description": _first(item, "descriptionText", "description") or "",
        "about": _first(item, "companyDescription") or "",
        "industries": ", ".join(industries) if isinstance(industries, list) else str(industries),
        "website": _first(item, "companyWebsite") or "",
        "size": int(size) if isinstance(size, (int, float)) or str(size or "").isdigit() else None,
        "poster_name": _first(item, "jobPosterName") or "",
        "poster_title": _first(item, "jobPosterTitle") or "",
        "poster_url": str(_first(item, "jobPosterProfileUrl") or "").split("?")[0],
    }
    return info, job


def collect(terms: list[str], places: list[str], days: int, token: str, per_title: int | None = None,
            details: bool = True) -> list[tuple[dict, Job]]:
    """Run the search on Apify and return [(company_info, Job)]. Raises ApifyError on any failure."""
    if not token:
        raise ApifyError("APIFY_TOKEN is missing")
    payload = build_input(terms, places, days, per_title, details)
    run = apify.request("POST", f"/acts/{apify.actor_path(ACTOR)}/runs", token, json=payload)["data"]
    log.info("  Apify run started: %d search link(s)%s", len(payload["urls"]),
             f", up to {per_title} jobs each" if per_title else "")
    waited = 0
    while run["status"] in ("READY", "RUNNING") and waited < MAX_WAIT_SECONDS:
        try:
            time.sleep(POLL_SECONDS)
        except KeyboardInterrupt:      # Ctrl+C: stop the Apify run too, or it keeps running (and billing)
            log.warning("  Stopping the Apify run so it doesn't keep charging you...")
            try:
                apify.request("POST", f"/actor-runs/{run['id']}/abort", token)
            except ApifyError:
                log.warning("  Could not stop it. Abort it by hand on apify.com > Runs.")
            raise
        waited += POLL_SECONDS
        run = apify.request("GET", f"/actor-runs/{run['id']}", token)["data"]
        if waited % 60 == 0:
            log.info("  ...still running (%d min)", waited // 60)

    items = apify.request("GET", f"/datasets/{run['defaultDatasetId']}/items", token,
                          params={"clean": "true", "format": "json"}, timeout=120)
    jobs = to_jobs(items, days)
    if run["status"] != "SUCCEEDED":     # ran out of credit / failed / timed out: hand back what we got
        raise ApifyError(f"run ended with status {run['status']} (out of credit?)", partial=jobs)
    if not items:
        raise ApifyError("Apify finished but returned 0 rows (LinkedIn may have changed its search links)")
    return jobs


def to_jobs(items, days: int) -> list[tuple[dict, Job]]:
    """Map rows, drop jobs older than the window (the URL date filter isn't fully reliable) and duplicates."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    out, seen, too_old = [], set(), 0
    for item in items if isinstance(items, list) else []:
        mapped = to_job(item)
        if not mapped:
            continue
        if mapped[1].posted and mapped[1].posted < cutoff:
            too_old += 1
            continue
        key = mapped[1].job_id or mapped[1].url
        if key in seen:
            continue
        seen.add(key)
        out.append(mapped)
    log.info("  Apify returned %d unique jobs (%d dropped as older than %d days)", len(out), too_old, days)
    return out
