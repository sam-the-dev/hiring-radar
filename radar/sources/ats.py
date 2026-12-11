"""Source 2: public job-board APIs of Lever, Greenhouse and Ashby (free, no key).

  1. Google (via Serper) for job pages on each ATS that mention a title + location.
  2. Pull the company "slug" out of each link (jobs.lever.co/<slug>/...).
  3. Call that ATS's public JSON API to get ALL of the company's open jobs in one call.
  4. Keep jobs whose title matches one of our lookalike titles and whose location matches.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone

from ..http import get_json
from ..models import Job
from ..search import google

log = logging.getLogger(__name__)

ATS_PATTERNS = {
    "lever": (["jobs.lever.co"], re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)")),
    "greenhouse": (["boards.greenhouse.io", "job-boards.greenhouse.io"],
                   re.compile(r"(?:job-)?boards\.greenhouse\.io/([A-Za-z0-9_.-]+)")),
    "ashby": (["jobs.ashbyhq.com"], re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
}
IGNORED_SLUGS = {"embed", "v1", "api", "search", "jobs"}


def extract_slug(ats: str, url: str) -> str | None:
    """'https://jobs.lever.co/leadkart/abc-123' -> 'leadkart'."""
    match = ATS_PATTERNS[ats][1].search(url)
    if not match:
        return None
    slug = match.group(1).strip().lower()
    return None if slug in IGNORED_SLUGS else slug


def title_matches(title: str, titles: list[str]) -> bool:
    """Whole-phrase, case-insensitive: 'SDR' matches 'SDR - Bangalore' but not 'SDRAM Engineer'."""
    t = title.lower()
    return any(re.search(rf"\b{re.escape(x.lower())}\b", t) for x in titles)


def location_matches(location: str, region) -> bool:
    """region: one place or a list of place words (any of them counts). Remote / blank also count."""
    loc = (location or "").lower()
    words = [region] if isinstance(region, str) else list(region or [])
    return not words or any(w.lower() in loc for w in words if w) or loc.strip() in {"remote", ""}


def _iso_from_ms(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return ""


def fetch_lever(slug: str) -> tuple[str, list[Job]]:
    data = get_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}) or []
    jobs = [Job(title=p.get("text", ""), location=(p.get("categories") or {}).get("location", "") or "",
                url=p.get("hostedUrl", ""), posted=_iso_from_ms(p.get("createdAt")), source="lever")
            for p in data if isinstance(p, dict)]
    return slug.replace("-", " ").title(), jobs


def fetch_greenhouse(slug: str) -> tuple[str, list[Job]]:
    board = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}") or {}
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs") or {}
    jobs = [Job(title=j.get("title", ""), location=(j.get("location") or {}).get("name", "") or "",
                url=j.get("absolute_url", ""), posted=(j.get("updated_at") or "")[:10], source="greenhouse")
            for j in data.get("jobs", [])]
    return board.get("name") or slug.title(), jobs


def fetch_ashby(slug: str) -> tuple[str, list[Job]]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}") or {}
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations", [])
                                            if isinstance(s, dict)]
        jobs.append(Job(title=j.get("title", ""), location=" / ".join(filter(None, locs)),
                        url=j.get("jobUrl", ""), posted=(j.get("publishedAt") or "")[:10], source="ashby"))
    return slug.replace("-", " ").title(), jobs


FETCHERS = {"lever": fetch_lever, "greenhouse": fetch_greenhouse, "ashby": fetch_ashby}


TITLES_PER_QUERY = 4     # Google allows ~32 words per search, so we OR a few titles at a time


def collect(titles: list[str], region, serper_key: str, exclude: list[str],
            days: int | None = None, country: str = "") -> list[tuple[dict, Job]]:
    """region: a place or list of place words to keep. country: added to the Google search (wider net)."""
    if not serper_key:
        log.info("ATS source skipped: no SERPER_API_KEY")
        return []
    groups = [titles[i:i + TITLES_PER_QUERY] for i in range(0, len(titles), TITLES_PER_QUERY)]
    slugs: dict[str, set[str]] = {ats: set() for ats in ATS_PATTERNS}
    for ats, (sites, _) in ATS_PATTERNS.items():
        for site in sites:
            for group in groups:
                ors = " OR ".join(f'"{t}"' for t in group)
                where = country or (region if isinstance(region, str) else "")
                for r in google(f"site:{site} ({ors}) {where}".strip(), serper_key, num=30):   # up to 3 pages
                    slug = extract_slug(ats, r.get("link", ""))
                    if slug and not any(x in slug for x in exclude):
                        slugs[ats].add(slug)
    log.info("  ATS companies discovered: %s", {k: len(v) for k, v in slugs.items()})

    cutoff = (date.today() - timedelta(days=days)).isoformat() if days else ""
    out: list[tuple[dict, Job]] = []
    for ats, found in slugs.items():
        for slug in sorted(found):
            name, jobs = FETCHERS[ats](slug)
            for j in jobs:
                if cutoff and j.posted and j.posted < cutoff:
                    continue                                   # older than the window, same rule as LinkedIn
                if title_matches(j.title, titles) and location_matches(j.location, region):
                    out.append(({"name": name, "linkedin_url": ""}, j))
    log.info("  ATS jobs matching your titles: %d", len(out))
    return out
