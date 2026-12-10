"""Shared HTTP session: retries, timeouts, polite delays and browser-like headers."""

from __future__ import annotations

import logging
import random
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

TIMEOUT = 20  # seconds

BROWSER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
]


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1.0, status_forcelist=(500, 502, 503, 504),
                  allowed_methods=("GET", "POST"))
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers["User-Agent"] = BROWSER_AGENTS[0]
    return session


SESSION = make_session()


def get_json(url: str, **kwargs):
    """GET -> parsed JSON, or None on any failure (logged, never raised)."""
    try:
        resp = SESSION.get(url, timeout=TIMEOUT, **kwargs)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("GET %s failed: %s", url, exc)
        return None


def polite_get(url: str, params: dict | None = None, min_wait: float = 2.0, max_wait: float = 4.0,
               max_backoffs: int = 4) -> requests.Response | None:
    """GET for sites that rate-limit (LinkedIn): random pause first, rotate User-Agent,
    and on HTTP 429 wait 10s, 20s, 40s... before retrying."""
    time.sleep(random.uniform(min_wait, max_wait))
    wait = 10.0
    for _ in range(max_backoffs + 1):
        try:
            resp = SESSION.get(url, params=params, timeout=TIMEOUT,
                               headers={"User-Agent": random.choice(BROWSER_AGENTS)})
        except requests.RequestException as exc:
            log.warning("GET %s failed: %s", url, exc)
            return None
        if resp.status_code != 429:
            return resp
        log.info("Rate limited, waiting %.0fs", wait)
        time.sleep(wait)
        wait *= 2
    log.warning("Gave up on %s after repeated rate limits", url)
    return None
