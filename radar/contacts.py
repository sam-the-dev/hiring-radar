"""Find decision makers with a PERSONA WATERFALL, from public Google results (no LinkedIn login).

1. Pick the persona order for this company's size (config.yaml -> persona_brackets).
   e.g. <50 people: founder -> ceo -> head_sales -> head_growth
2. Google:  site:linkedin.com/in "<Company>" ("founder" OR "ceo" OR "head of sales" ...)
3. Keep profiles that mention the company, rank each by the FIRST persona it matches.
4. Best = Primary, next different person = Backup.
5. If fewer than 2 found, run a second search with the rest of the personas (e.g. talent, hr).
Emails are NOT found here. That's stage 2 (enrich.py), only for rows you tick.
"""

from __future__ import annotations

import logging
import re

from .models import Company, Contact
from .search import google

log = logging.getLogger(__name__)


def parse_linkedin_title(title: str) -> tuple[str, str]:
    """'Rohan Mehta - Co-founder & CEO - LeadKart | LinkedIn' -> ('Rohan Mehta', 'Co-founder & CEO')."""
    clean = re.sub(r"\s*\|\s*LinkedIn.*$", "", title).strip()
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", clean) if p.strip()]
    if not parts:
        return "", ""
    name = parts[0].strip(" '\"\u2018\u2019\u201c\u201d.,")      # Google sometimes leaves stray quotes
    return name, (parts[1] if len(parts) > 1 else "")


def persona_order(size: int | None, cfg: dict) -> list[str]:
    brackets = cfg.get("persona_brackets", [])
    if not brackets:
        return ["founder", "ceo", "head_sales"]
    if size is None:
        return brackets[int(cfg.get("default_bracket_when_size_unknown", 0))]["order"]
    for b in brackets:
        if size <= b["max_size"]:
            return b["order"]
    return brackets[-1]["order"]


def match_persona(text: str, order: list[str], keywords: dict) -> int | None:
    """Index of the first persona in `order` whose keywords appear in text, else None."""
    t = f" {text.lower()} "
    for i, persona in enumerate(order):
        for kw in keywords.get(persona, []):
            if re.search(rf"(?<![a-z]){re.escape(kw.lower())}(?![a-z])", t):
                return i
    return None


def _search(company: Company, personas: list[str], keywords: dict, serper_key: str) -> list[tuple[int, Contact]]:
    terms = []
    for p in personas:
        terms += [f'"{k}"' for k in keywords.get(p, [])[:2]]      # top 2 keywords per persona keeps query short
    query = f'site:linkedin.com/in "{company.name}" ({" OR ".join(terms)})'
    found = []
    for r in google(query, serper_key, num=10):
        link = r.get("link", "")
        if "linkedin.com/in/" not in link:
            continue
        name, title = parse_linkedin_title(r.get("title", ""))
        text = f"{r.get('title', '')} {r.get('snippet', '')}"
        if not name or company.name.lower() not in text.lower():
            continue                                              # profile doesn't mention this company
        rank = match_persona(title or text, personas, keywords)
        if rank is None:
            continue
        found.append((rank, Contact(name=name, title=title, linkedin=link.split("?")[0], persona=personas[rank])))
    return found


def find_contacts(company: Company, cfg: dict, serper_key: str) -> Company:
    if not serper_key:
        return company
    keywords = cfg.get("persona_keywords", {})
    order = persona_order(company.size, cfg)
    found = _search(company, order, keywords, serper_key)

    if len({c.linkedin for _, c in found}) < 2:                   # waterfall: try the remaining personas
        rest = [p for p in keywords if p not in order]
        if rest:
            found += [(len(order) + r, c) for r, c in _search(company, rest, keywords, serper_key)]

    found.sort(key=lambda rc: rc[0])
    people: list[Contact] = []
    for _, c in found:
        if all(c.linkedin != p.linkedin for p in people):
            people.append(c)
    company.primary = people[0] if people else None
    company.backup = people[1] if len(people) > 1 else None
    return company
