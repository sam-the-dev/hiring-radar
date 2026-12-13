"""Small Apify helpers shared by the job search and the decision-maker lookup.

Docs: https://docs.apify.com/api/v2
  run_sync   POST /acts/<actor>/run-sync-get-dataset-items   (waits up to 5 min, returns the rows)
"""

from __future__ import annotations

import requests

from .http import SESSION

API = "https://api.apify.com/v2"
SYNC_TIMEOUT = 330          # Apify itself stops a sync run at 300 seconds


class ApifyError(Exception):
    """Apify could not run (no token, no credit, bad input, outage). `partial` holds rows we did get."""

    def __init__(self, msg: str, partial: list | None = None):
        super().__init__(msg)
        self.partial = partial or []


def actor_path(actor: str) -> str:
    return actor.replace("/", "~")


def request(method: str, path: str, token: str, **kwargs):
    """One Apify API call -> parsed JSON. Raises ApifyError with Apify's own reason on failure."""
    try:
        resp = SESSION.request(method, f"{API}{path}", headers={"Authorization": f"Bearer {token}"},
                               timeout=kwargs.pop("timeout", 30), **kwargs)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as exc:
        body = exc.response.text[:200] if exc.response is not None else ""
        raise ApifyError(f"{exc} {body}".strip()) from exc
    except (requests.RequestException, ValueError) as exc:
        raise ApifyError(str(exc)) from exc


def run_sync(actor: str, payload: dict, token: str) -> list[dict]:
    """Run an actor and return its result rows in one call. Fine for runs that finish within 5 minutes."""
    if not token:
        raise ApifyError("APIFY_TOKEN is missing")
    rows = request("POST", f"/acts/{actor_path(actor)}/run-sync-get-dataset-items", token, json=payload,
                   params={"clean": "true"}, timeout=SYNC_TIMEOUT)
    return rows if isinstance(rows, list) else []
