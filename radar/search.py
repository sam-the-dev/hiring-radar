"""Google search through Serper.dev (free signup credits)."""

from __future__ import annotations

import logging

import requests

from .http import SESSION, TIMEOUT

log = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"
CALLS = {"count": 0}          # how many Serper credits this run used (printed at the end)


def google(query: str, api_key: str, num: int = 20, country: str = "in") -> list[dict]:
    """Return Serper 'organic' results: [{title, link, snippet}, ...]. Empty list on failure."""
    CALLS["count"] += 1
    try:
        resp = SESSION.post(
            SERPER_URL,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json={"q": query, "num": num, "gl": country},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json().get("organic", [])
    except (requests.RequestException, ValueError) as exc:
        log.warning("Search failed for %r: %s", query, exc)
        return []
