"""Source 3 (off by default): YC companies marked "hiring", via the free open-source yc-oss API.

No job titles, so these only get a small intent score. Turn on in config.yaml -> sources.yc.
"""

from __future__ import annotations

import logging

from ..http import get_json
from ..models import Company

log = logging.getLogger(__name__)

HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"


def collect(region: str, size_min: int, size_max: int) -> list[Company]:
    out: list[Company] = []
    for c in get_json(HIRING_URL) or []:
        where = " ".join(c.get("regions") or []) + " " + (c.get("all_locations") or "")
        if region and region.lower() not in where.lower():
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
    log.info("  YC hiring companies in %s: %d", region, len(out))
    return out
