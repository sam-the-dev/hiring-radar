"""Plain data objects that move through the pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

# Legal suffixes stripped when building a company key, so "LeadKart Pvt Ltd" == "LeadKart"
_SUFFIXES = r"\b(private limited|pvt\.? ltd\.?|pvt|ltd\.?|limited|inc\.?|llc|llp|corp\.?|co\.?|gmbh|technologies private limited)\b"


def company_key(name: str) -> str:
    """Stable id for a company across sources and days: lowercase, no suffixes, letters+digits only."""
    n = re.sub(_SUFFIXES, " ", name.lower())
    return re.sub(r"[^a-z0-9]", "", n)


@dataclass
class Job:
    title: str
    location: str
    url: str
    posted: str = ""              # ISO date, e.g. "2026-12-08"
    source: str = ""              # linkedin | lever | greenhouse | ashby
    job_id: str = ""              # LinkedIn job id, used to fetch the description


@dataclass
class Contact:
    name: str
    title: str
    linkedin: str
    persona: str                  # which persona rule matched, e.g. "founder"


@dataclass
class Company:
    name: str
    jobs: list[Job] = field(default_factory=list)
    linkedin_url: str = ""        # company page, from LinkedIn job cards
    website: str = ""
    size: int | None = None
    description: str = ""         # job description or homepage text fed to the LLM
    about: str = ""               # the company's own LinkedIn "About" text (Apify), the best "what do they do" signal
    industries: str = ""          # LinkedIn industry label(s) for the company or job

    # Filled by qualify.py
    skip: bool | None = None          # the AI matched one of your skip_if rules (e.g. staffing firm)
    skip_reason: str = ""             # short reason for that match
    role_match: bool | None = None    # the AI read the job post: is it the kind of role you track (job_must_be)?
    category: str = ""                # e.g. "B2B SaaS", "plywood manufacturer"
    gtm_fit: int | None = None        # 0-10: how good a customer this is for your offer (the AI's judgement)
    what_they_do: str = ""
    sells_to: str = ""            # who their customers are
    where_we_help: str = ""       # where my automation fits into their sales process
    fit_reason: str = ""

    # Filled by scoring.py
    intent: int = 0
    fit: int = 0
    reach: int = 0

    # Filled by contacts.py
    primary: Contact | None = None
    backup: Contact | None = None
    poster: Contact | None = None     # who posted the job on LinkedIn (often the hiring manager or a recruiter)

    @property
    def key(self) -> str:
        return company_key(self.name)

    @property
    def score(self) -> int:
        return self.intent + self.fit + self.reach

    @property
    def domain(self) -> str:
        if not self.website:
            return ""
        host = urlparse(self.website if "//" in self.website else f"https://{self.website}").netloc
        return host.lower().removeprefix("www.")

    @property
    def newest_post(self) -> str:
        dates = [j.posted for j in self.jobs if j.posted]
        return max(dates) if dates else ""

    @property
    def signal(self) -> str:
        if not self.jobs:
            return "Listed as hiring (no role detail)"
        titles = sorted({j.title for j in self.jobs})
        shown = ", ".join(titles[:3]) + (" ..." if len(titles) > 3 else "")
        return f"Hiring {len(self.jobs)}: {shown}"
