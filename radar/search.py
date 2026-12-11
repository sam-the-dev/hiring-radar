"""Google search through Serper.dev (free signup credits)."""

from __future__ import annotations

import logging

import requests

from .http import SESSION, TIMEOUT

log = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"
CALLS = {"count": 0}          # how many Serper credits this run used (printed at the end)


PAGE_SIZE = 10                # Google (and so Serper) now gives max 10 results per page; num=100 -> HTTP 400


def google(query: str, api_key: str, num: int = 10, country: str = "in") -> list[dict]:
    """Return Serper 'organic' results: [{title, link, snippet}, ...]. Empty list on failure.
    Asking for more than 10 reads several pages (1 credit each) and stops early when a page comes back short."""
    out: list[dict] = []
    pages = max(1, -(-num // PAGE_SIZE))
    for page in range(1, pages + 1):
        CALLS["count"] += 1
        body = {"q": query, "num": min(num, PAGE_SIZE), "gl": country}
        if page > 1:
            body["page"] = page
        try:
            resp = SESSION.post(SERPER_URL, headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                                json=body, timeout=TIMEOUT)
            if resp.status_code >= 400:     # show Serper's own reason ("Not enough credits", "Query too long"...)
                log.warning("Search failed for %r: HTTP %s %s", query[:120], resp.status_code, resp.text[:200])
                break
            found = resp.json().get("organic", [])
        except (requests.RequestException, ValueError) as exc:
            log.warning("Search failed for %r: %s", query[:120], exc)
            break
        out += found
        if len(found) < PAGE_SIZE:
            break
    return out[:num]
