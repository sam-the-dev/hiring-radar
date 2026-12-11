"""Source 3 (off by default): YC companies marked "hiring", via the free open-source yc-oss API.

No job titles, so these only get a small intent score. Turn on in config.yaml -> sources.yc.
"""

from __future__ import annotations

import logging

from ..http import get_json
from ..models import Company

log = logging.getLogger(__name__)

HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"


def collect(region, size_min: int, size_max: int) -> list[Company]:
    """region: one place or a list of place words; a company matches if any word is in its locations."""
    words = [region] if isinstance(region, str) else list(region or [])
    out: list[Company] = []
    for c in get_json(HIRING_URL) or []:
        where = " ".join(c.get("regions") or []) + " " + (c.get("all_locations") or "")
        if words and not any(w.lower() in where.lower() for w in words if w):
            continue
        size = c.get("team_size")
        if isinstance(size, int) and not (size_min <= size <= size_max):
            continue
        industries = [i.lower() for i in c.get("industries") or []]
        if (c.get("industry") or "").lower() != "b2b" and "b2b" not in industries:
            continue
        out.append(Company(name=c.get("name", ""), website=c.get("website", ""),
                           size=size if isinstance(size, int) else None,
                           description=c.get("one_liner") or (c.get("long_description") or "")[:500]))
    log.info("  YC hiring companies in %s: %d", ", ".join(words[:4]), len(out))
    return out
