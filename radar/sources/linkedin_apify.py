"""LinkedIn jobs through an Apify actor: Apify scrapes LinkedIn's public job pages in parallel on its
own proxies, so a big search takes minutes instead of an hour. No LinkedIn login.

DEFAULT ACTOR: curious_coder/linkedin-jobs-scraper  (most used LinkedIn-jobs actor on Apify)
  Input we send:
    urls            one LinkedIn job-search URL per title, e.g.
                    https://www.linkedin.com/jobs/search/?keywords=SDR&location=India&f_TPR=r2592000
                    (f_TPR = "posted within N seconds", so 2592000 = 30 days)
    scrapeCompany   true -> company size, website, description (extra requests, slower)
    limitPerSource  cap per title (only for quick test runs; empty = everything LinkedIn returns, max ~1,000)
  README notes we rely on:
    - urls is an array of plain strings; when urls are given, the actor's own keyword/date fields are ignored,
      so the date filter lives in the URL (f_TPR) and we double-check postedAt ourselves after the run.
    - LinkedIn caps each search at ~1,000 jobs (the actor's splitByLocation option works around it; not used yet).
    - Pay per event, "from $1.00 / 1,000 results"; scrapeCompany adds requests per job (slower).
    - The sample output may be outdated, so run once and check the fields.
  Output fields we use:
    id, link, title, location, postedAt, descriptionText, industries
    companyName, companyLinkedinUrl, companyWebsite, companyEmployeesCount, companyDescription
    jobPosterName, jobPosterTitle, jobPosterProfileUrl   (the person who posted the job, when shown)
  Price: from $1 per 1,000 jobs (check the actor's Pricing tab before big runs).

Also understood (field names are mapped automatically): leadharbor/linkedin-jobs-scraper,
fetch_cat/linkedin-jobs-scraper.

API flow (https://docs.apify.com/api/v2):
  POST /v2/acts/<actor>/runs  ->  poll GET /v2/actor-runs/<id> every 10s  ->  GET /v2/datasets/<id>/items
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import date, timedelta
from urllib.parse import urlencode

import requests

from ..http import SESSION, TIMEOUT
from ..models import Job

log = logging.getLogger(__name__)

API = "https://api.apify.com/v2"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 40 * 60
DEFAULT_ACTOR = "curious_coder/linkedin-jobs-scraper"


def search_url(title: str, location: str, days: int) -> str:
    q = {"keywords": title, "location": location, "f_TPR": f"r{days * 86400}"}
    return "https://www.linkedin.com/jobs/search/?" + urlencode(q)


def build_input(actor: str, titles: list[str], location, days: int, per_title: int | None,
                details: bool = True) -> dict:
    """Translate our settings into each actor's own input names. per_title=None means 'everything'.
    location can be one place or a list (curious_coder: one search link per title x place)."""
    places = [location] if isinstance(location, str) else list(location)
    location = places[0]
    if "curious_coder" in actor:
        body = {"urls": [search_url(t, p, days) for p in places for t in titles], "scrapeCompany": details}
        if per_title:
            body["limitPerSource"] = per_title
        return body
    if "fetch_cat" in actor:
        posted = "past24h" if days <= 1 else "pastWeek" if days <= 7 else "pastMonth" if days <= 31 else "any"
        return {"keywords": titles, "location": location, "datePosted": posted,
                "maxItems": (per_title or 1000) * len(titles), "includeDetails": details}
    posted = "day" if days <= 1 else "week" if days <= 7 else "month" if days <= 31 else "any"   # leadharbor
    return {"keywords": titles, "location": location, "datePosted": posted,
            "maxJobsPerKeyword": min(per_title or 1000, 1000), "fetchDetails": details}


def _first(item: dict, *names):
    for n in names:
        v = item.get(n)
        if v not in (None, "", []):
            return v
    return None


def to_job(item: dict) -> tuple[dict, Job] | None:
    """Map one result row (any supported actor) to (company_info, Job)."""
    company = _first(item, "companyName", "company") or ""
    title = _first(item, "title") or ""
    if not company or not title:
        return None
    size = _first(item, "companyEmployeesCount", "companyEmployeeCount")
    job = Job(
        title=title,
        location=_first(item, "location") or "",
        url=str(_first(item, "link", "url", "jobUrl") or "").split("?")[0],
        posted=str(_first(item, "postedAt") or "")[:10],
        source="linkedin",
        job_id=str(_first(item, "id", "jobId") or ""),
    )
    info = {
        "name": company,
        "linkedin_url": str(_first(item, "companyLinkedinUrl", "companyUrl") or "").split("?")[0],
        "description": _first(item, "descriptionText", "description") or "",
        "website": _first(item, "companyWebsite") or "",
        "size": int(size) if isinstance(size, (int, float)) or str(size or "").isdigit() else None,
        "poster_name": _first(item, "jobPosterName", "posterFullName") or "",
        "poster_title": _first(item, "jobPosterTitle", "posterHeadline") or "",
        "poster_url": str(_first(item, "jobPosterProfileUrl", "posterProfileUrl") or "").split("?")[0],
    }
    return info, job


NET_PATIENCE_SECONDS = 600     # your internet can drop for up to 10 minutes before we give up on Apify


def _request(method: str, path: str, token: str, **kwargs):
    # "Connection: close" = new connection per call. We poll every 10s and Apify drops idle keep-alive
    # connections in between, which otherwise shows up as harmless "Retrying... RemoteDisconnected" warnings.
    # If YOUR internet drops (Wi-Fi blip, "getaddrinfo failed"), we wait and try again instead of
    # abandoning a run that is already paid for. Starting a run (POST) is only retried when the request
    # never left your laptop, so we can't start the same run twice.
    waited = 0
    while True:
        try:
            resp = SESSION.request(method, f"{API}{path}", timeout=TIMEOUT,
                                   headers={"Authorization": f"Bearer {token}", "Connection": "close"}, **kwargs)
            break
        except requests.exceptions.ConnectionError as exc:
            never_sent = any(s in str(exc) for s in ("NameResolution", "getaddrinfo", "Failed to establish"))
            if (method != "GET" and not never_sent) or waited >= NET_PATIENCE_SECONDS:
                raise
            log.warning("  No internet right now (%s). Waiting 30s and trying again...", type(exc).__name__)
            time.sleep(30)
            waited += 30
    resp.raise_for_status()
    return resp.json()


class ApifyUnavailable(Exception):
    """Apify couldn't run, or stopped half-way (no credit left, bad token, Apify down).
    `partial` holds the jobs it did get. radar.py keeps those and lets the free mode fetch the rest."""

    def __init__(self, msg: str, partial: list | None = None):
        super().__init__(msg)
        self.partial = partial or []


def collect(titles: list[str], location: str, days: int, token: str, actor: str = DEFAULT_ACTOR,
            per_title: int | None = None, details: bool = True) -> list[tuple[dict, Job]]:
    if not token:
        raise ApifyUnavailable("APIFY_TOKEN is missing in .env")
    payload = build_input(actor, titles, location, days, per_title, details)
    cache = _cache_path(actor, payload)
    items = _load_cache(cache)
    if items is None and REUSE_LATEST_TODAY["on"]:      # --reuse-apify: settings changed, but reuse today's download
        latest = _latest_cache_today()
        if latest:
            cache, items = latest, _load_cache(latest)
    if items is not None:
        log.info("  Re-using today's saved Apify results (%d rows, $0): %s", len(items), cache)
        return _to_jobs(items, days, 0)
    waited = 0
    try:
        run = _request("POST", f"/acts/{actor.replace('/', '~')}/runs", token, json=payload)["data"]
        log.info("  Apify run started: %s, %d search(es)%s", actor, len(titles),
                 f", up to {per_title} jobs each" if per_title else "")
        while run["status"] in ("READY", "RUNNING") and waited < MAX_WAIT_SECONDS:
            try:
                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:      # Ctrl+C: stop the Apify run too, or it keeps running (and billing)
                log.warning("  Stopping the Apify run so it doesn't keep charging you...")
                try:
                    _request("POST", f"/actor-runs/{run['id']}/abort", token)
                except requests.RequestException:
                    log.warning("  Could not stop it. Abort it by hand on apify.com > Runs.")
                raise
            waited += POLL_SECONDS
            run = _request("GET", f"/actor-runs/{run['id']}", token)["data"]
            if waited % 60 == 0:
                log.info("  ...still running (%d min)", waited // 60)
        if run["status"] != "SUCCEEDED":
            log.warning("  Apify run ended with status %s. Using whatever rows it saved.", run["status"])
        items = _request("GET", f"/datasets/{run['defaultDatasetId']}/items", token,
                         params={"clean": "true", "format": "json"})
    except requests.HTTPError as exc:
        body = exc.response.text[:200] if exc.response is not None else ""
        raise ApifyUnavailable(f"{exc} {body}".strip()) from exc
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise ApifyUnavailable(str(exc)) from exc
    if run["status"] != "SUCCEEDED":     # ran out of credit / failed half-way: keep what we got, free mode does the rest
        raise ApifyUnavailable(f"run ended with status {run['status']} (out of credit?)",
                               partial=_to_jobs(items, days, waited))

    _save_cache(cache, items)
    return _to_jobs(items, days, waited)


CACHE_DIR = os.path.join("output", "apify_cache")
REUSE_LATEST_TODAY = {"on": False}


def _latest_cache_today() -> str | None:
    try:
        files = [f for f in os.listdir(CACHE_DIR) if f.startswith(date.today().isoformat()) and f.endswith(".json")]
    except OSError:
        return None
    files.sort(key=lambda f: os.path.getmtime(os.path.join(CACHE_DIR, f)))
    return os.path.join(CACHE_DIR, files[-1]) if files else None


def _cache_path(actor: str, payload: dict) -> str:
    """Same search on the same day = same file. Re-running after a crash then costs $0 on Apify."""
    digest = hashlib.sha1(json.dumps([actor, payload], sort_keys=True).encode()).hexdigest()[:10]
    return os.path.join(CACHE_DIR, f"{date.today().isoformat()}_{digest}.json")


def _load_cache(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_cache(path: str, items) -> None:
    if not isinstance(items, list) or not items:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
    except OSError as exc:
        log.warning("  Could not save Apify results locally: %s", exc)


def _to_jobs(items, days: int, waited: int) -> list[tuple[dict, Job]]:
    # The README says URL filters can be "auto-converted" after LinkedIn's AI-search change and that this
    # isn't guaranteed to work 100%. So we don't trust the date filter blindly: drop anything older here too.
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
    log.info("  Apify returned %d unique jobs in %ds (%d dropped as older than %d days)",
             len(out), waited, too_old, days)
    return out
