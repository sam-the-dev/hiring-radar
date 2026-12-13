"""Find the right person at each company, from the company's website domain, through an Apify actor.

Default actor: b2bsearch/domain-to-decision-makers. One call handles a whole batch of domains and returns
founders and senior leaders (name, title, LinkedIn URL). Its data comes from a business-contact database,
so check a profile before you message someone. Costs about $3 per 1,000 people returned.

Who becomes Primary:
  1. persona_brackets (config.yaml) pick the preferred roles for the company's size, in order.
  2. Anyone whose role has 0 points in reach_points (HR, recruiters) is never picked. A blank is better than a
     wrong name.
  3. Best match = Primary, next different person = Backup.
"""

from __future__ import annotations

import logging
import re

from . import apify
from .apify import ApifyError
from .models import Company, Contact
from .qualify import find_website
from .scoring import reach_points

log = logging.getLogger(__name__)


def persona_order(size: int | None, brackets: list) -> list[str]:
    """Preferred personas for a company of this size. Unknown size uses the first (smallest) bracket."""
    if not brackets:
        return ["founder", "ceo", "head_sales"]
    if size is None:
        return brackets[0]["order"]
    for b in brackets:
        if size <= b["max_size"]:
            return b["order"]
    return brackets[-1]["order"]


def _words(text: str) -> str:
    """'Director - Sales' and 'Director, Sales' both become ' director sales '."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower())) + " "


def match_persona(title: str, order: list[str], keywords: dict) -> str:
    """Which persona a job title belongs to: the first of `order`, then any other persona in `keywords`.
    "other" when nothing matches. Punctuation is ignored."""
    t = _words(title)
    for persona in order + [p for p in keywords if p not in order]:
        for kw in keywords.get(persona, []):
            if _words(kw) in t:
                return persona
    return "other"


def _domain(value: str) -> str:
    host = value.lower().split("//")[-1].split("/")[0]
    return host.removeprefix("www.")


def _linkedin(url: str) -> str:
    return (url or "").split("?")[0].replace("://linkedin.com", "://www.linkedin.com")


def pick_people(rows: list[dict], c: Company, s) -> list[Contact]:
    """Turn the actor's rows for ONE company into ranked contacts (best first). HR-type roles are dropped."""
    order = persona_order(c.size, s.persona_brackets)
    points = reach_points(s.reach_points)
    ranked = []
    for r in rows:
        name, title = str(r.get("fullName") or "").strip(), str(r.get("jobTitle") or "").strip()
        link = _linkedin(str(r.get("linkedinUrl") or ""))
        if r.get("_status", "found") != "found" or not name or not link:
            continue
        persona = match_persona(title, order, s.persona_keywords)
        if points.get(persona, points["other"]) <= 0:
            continue
        rank = order.index(persona) if persona in order else len(order)
        ranked.append((rank, int(r.get("_rank") or 99), Contact(name=name, title=title, linkedin=link, persona=persona)))
    ranked.sort(key=lambda x: (x[0], x[1]))
    people: list[Contact] = []
    for _, _, contact in ranked:
        if all(contact.linkedin != p.linkedin for p in people):
            people.append(contact)
    return people


def find_contacts(companies: list[Company], s) -> None:
    """Fill primary and backup on every company, in ONE Apify call. A failure leaves contacts blank (the lead is
    still saved) and is logged. Companies without a website get one Google search for it first."""
    for c in companies:
        c.website = c.website or find_website(c.name, s.serper_key)
    by_domain: dict[str, list[Company]] = {}
    for c in companies:
        if c.domain:
            by_domain.setdefault(c.domain, []).append(c)
    if not by_domain:
        return
    cfg = s.contacts
    payload = {"domains": list(by_domain), "roles": cfg["roles"], "maxPerCompany": cfg["per_company"],
               "includeEmails": False}
    try:
        rows = apify.run_sync(cfg["actor"], payload, s.apify_token)
    except ApifyError as exc:
        log.warning("Decision-maker lookup failed (%s). Saving these leads without contacts.", str(exc)[:200])
        return
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(_domain(str(r.get("domain") or r.get("_input.domain") or "")), []).append(r)
    for domain, group in by_domain.items():
        for c in group:
            people = pick_people(grouped.get(domain, []), c, s)
            c.primary = people[0] if people else None
            c.backup = people[1] if len(people) > 1 else None
