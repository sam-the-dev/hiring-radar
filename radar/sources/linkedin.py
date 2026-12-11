"""Source 1 (main): LinkedIn's PUBLIC job search, the same pages anyone sees logged out.

No login, no cookies, no account. Your LinkedIn profile is never touched.

  Search:  https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search
           ?keywords=<title>&location=<place>&f_TPR=r<seconds>&start=<offset>
           Returns an HTML list of job cards, ~10 to 25 per page. LinkedIn stops at ~1,000 per search.
  Detail:  https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/<job_id>
           Returns the full description + "Industries", "Seniority level" etc.

We wait 2-4 seconds between pages and back off on HTTP 429 (rate limit), see http.polite_get.
"""

from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup

from ..http import polite_get
from ..models import Job

log = logging.getLogger(__name__)


class LinkedInBlocked(Exception):
    """LinkedIn showed a sign-in wall / security check instead of jobs. We stop the free mode for this
    run instead of hammering it (which is what gets an IP blocked for longer)."""


BLOCK_URL_HINTS = ("authwall", "/login", "/checkpoint", "/uas/", "challenge")
BLOCK_TEXT_HINTS = ("security verification", "captcha", "verify you are human", "let's do a quick security check",
                    "unusual activity", "join linkedin to see", "sign in to see")
_BLOCKED = {"reason": ""}


def blocked() -> str:
    return _BLOCKED["reason"]


def _check_blocked(resp, cards_found: bool) -> None:
    """Only called when a page gave us NO jobs, so a normal page can never trip it.
    LinkedIn's own bot-block code is HTTP 999."""
    url = (getattr(resp, "url", "") or "").lower()
    text = (getattr(resp, "text", "") or "")[:20000].lower()
    reason = ""
    if getattr(resp, "status_code", 200) == 999:
        reason = "LinkedIn returned its bot-block code (999)"
    elif any(h in url for h in BLOCK_URL_HINTS):
        reason = "LinkedIn sent us to a sign-in / security page"
    elif not cards_found and any(h in text for h in BLOCK_TEXT_HINTS):
        reason = "LinkedIn showed a sign-in / captcha page"
    if reason:
        _BLOCKED["reason"] = reason
        raise LinkedInBlocked(reason)

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
LINKEDIN_CAP = 1000      # LinkedIn never returns results past offset ~1000


def _text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def parse_cards(html: str) -> list[dict]:
    """Turn one page of job-card HTML into dicts. Tolerant: skips cards missing a title or company."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    cards = (soup.select("[data-entity-urn*='jobPosting']")      # normal case: one element per job
             or soup.select("div.base-card, div.job-search-card")
             or soup.select("li"))                                  # last resort if LinkedIn changes classes
    for card in cards:
        title = _text(card.select_one(".base-search-card__title"))
        company_el = card.select_one(".base-search-card__subtitle a") or card.select_one(".base-search-card__subtitle")
        company = _text(company_el)
        if not title or not company:
            continue
        link_el = card.select_one("a.base-card__full-link") or card.select_one("a[href*='/jobs/view/']")
        url = (link_el.get("href", "") if link_el else "").split("?")[0]
        urn = card.get("data-entity-urn", "")
        job_id = urn.rsplit(":", 1)[-1] if urn else ""
        if not job_id:
            m = re.search(r"-(\d{6,})/?$", url) or re.search(r"/view/(\d+)", url)
            job_id = m.group(1) if m else ""
        time_el = card.select_one("time")
        out.append({
            "title": title,
            "company": company,
            "company_url": (company_el.get("href", "") if company_el and company_el.name == "a" else "").split("?")[0],
            "location": _text(card.select_one(".job-search-card__location")),
            "url": url,
            "job_id": job_id,
            "posted": time_el.get("datetime", "") if time_el else "",
        })
    # Safety net: never return the same job twice.
    seen, unique = set(), []
    for c in out:
        k = c["job_id"] or c["url"] or (c["title"], c["company"])
        if k not in seen:
            seen.add(k)
            unique.append(c)
    return unique


def search(title: str, location: str, days: int, max_results: int = LINKEDIN_CAP,
           seen: set[str] | frozenset = frozenset()) -> list[dict]:
    """Page through results for one search, newest first (sortBy=DD). Stops at an empty page, LinkedIn's cap
    or max_results. Jobs whose id is in `seen` are dropped. We do NOT stop early when we meet old jobs:
    an earlier Apify run may have stopped half-way (out of credit), so new jobs can sit after old ones."""
    results: list[dict] = []
    start, pages = 0, 0
    while start < min(max_results, LINKEDIN_CAP):
        params = {"keywords": title, "location": location, "f_TPR": f"r{days * 86400}", "start": start,
                  "sortBy": "DD"}
        resp = polite_get(SEARCH_URL, params=params)
        if resp is None:
            break
        if resp.status_code != 200:
            _check_blocked(resp, False)
            break
        cards = parse_cards(resp.text)
        if not cards:
            _check_blocked(resp, False)
            break
        pages += 1
        new = [c for c in cards if (c["job_id"] or c["url"]) not in seen]
        results.extend(new)
        start += len(cards)
    log.info("  LinkedIn %-35s %4d new jobs (%d pages)", title[:35], len(results), pages)
    return results


def collect(titles: list[str], location: str, days: int,
            max_results: int = LINKEDIN_CAP, already_seen: set[str] | None = None) -> list[tuple[dict, Job]]:
    """All searches -> list of (company_info, Job). Same job found by two searches is kept once.
    max_results caps each search's paging (quick test runs). already_seen = job ids fetched in earlier runs."""
    seen_jobs: set[str] = set()
    out: list[tuple[dict, Job]] = []
    for title in titles:
        try:
            found = search(title, location, days, max_results, already_seen or frozenset())
        except LinkedInBlocked as exc:
            log.error("  %s. Stopping the free LinkedIn mode for this run (keeping the %d jobs found so far). "
                      "It usually clears in a few hours.", exc, len(out))
            break
        for c in found:
            jid = c["job_id"] or c["url"]
            if jid in seen_jobs:
                continue
            seen_jobs.add(jid)
            job = Job(title=c["title"], location=c["location"], url=c["url"], posted=c["posted"],
                      source="linkedin", job_id=c["job_id"])
            out.append(({"name": c["company"], "linkedin_url": c["company_url"]}, job))
    return out


def job_description(job_id: str, max_chars: int = 3500) -> str:
    """Full description + criteria (industry, seniority) for one job. Empty string on failure."""
    if not job_id or _BLOCKED["reason"]:
        return ""                 # blocked: radar.py falls back to the company homepage instead
    resp = polite_get(DETAIL_URL.format(job_id=job_id), min_wait=1.5, max_wait=3.0)
    if resp is None:
        return ""
    if resp.status_code != 200 or "show-more-less-html" not in resp.text and "description__text" not in resp.text:
        try:
            _check_blocked(resp, False)
        except LinkedInBlocked as exc:
            log.error("  %s. Using company homepages for descriptions instead.", exc)
        return ""
    soup = BeautifulSoup(resp.text, "html.parser")
    criteria = " | ".join(_text(li) for li in soup.select(".description__job-criteria-item"))
    body = _text(soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text"))
    return f"{criteria}\n{body}"[:max_chars].strip()
