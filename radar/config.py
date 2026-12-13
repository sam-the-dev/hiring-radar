"""Settings = config.yaml (what to search and who to sell to) + .env (secret keys)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

import yaml
from dotenv import load_dotenv

load_dotenv()


def title_matches(title: str, titles: list[str]) -> bool:
    """Whole-phrase, case-insensitive: 'SDR' matches 'SDR - Bangalore' but not 'SDRAM Engineer'."""
    t = title.lower()
    return any(re.search(rf"\b{re.escape(x.lower())}\b", t) for x in titles)


def _text(value) -> str:
    """Collapse a multi-line YAML block into one clean line."""
    return " ".join(str(value or "").split())


@dataclass
class Settings:
    raw: dict                                   # the whole config.yaml, for less-used options

    # Keys from .env (never hard-coded, never committed)
    serper_key: str = field(default_factory=lambda: os.getenv("SERPER_API_KEY", ""))
    apify_token: str = field(default_factory=lambda: os.getenv("APIFY_TOKEN", ""))
    llm_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY", ""))
    sheet_id: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEET_ID", ""))
    google_creds: str = field(default_factory=lambda: os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json"))

    # ---- what to search ----
    @property
    def locations(self) -> list[str]:
        """Cities to search, written the way LinkedIn shows them. Falls back to the single 'location'."""
        locs = [str(x).strip() for x in self.raw.get("locations") or [] if str(x).strip()]
        return locs or [str(self.raw.get("location", "India"))]

    @property
    def posted_within_days(self) -> int:
        return int(self.raw.get("posted_within_days", 30))

    @property
    def titles(self) -> list[str]:
        """All lookalike titles for the families we search."""
        fams = self.raw.get("title_families", {})
        out: list[str] = []
        for name in self.raw.get("search_families", []):
            for t in fams.get(name, []):
                if t not in out:
                    out.append(t)
        return out

    def title_ok(self, title: str) -> bool:
        """First, free job-title check (before any AI). title_must_match in config.yaml:
        true  = title must contain one of your exact titles (strict)
        loose = title must contain one of your titles OR any word in title_keywords
        false = keep every job"""
        mode = str(self.raw.get("title_must_match", "loose")).lower()
        if mode in ("false", "no", "off"):
            return True
        if mode == "loose":
            return title_matches(title, self.titles + list(self.raw.get("title_keywords") or []))
        return title_matches(title, self.titles)

    def search_terms_for(self, days: int) -> list[str]:
        """boolean_search: true | false | auto. true = ONE "A" OR "B" search per city. false = one per title.
        auto = one OR-search for short windows (daily runs), one per title for long ones."""
        titles = self.titles
        mode = self.raw.get("boolean_search", "auto")
        use = (days <= 7) if str(mode).lower() == "auto" else bool(mode)
        if use and len(titles) > 1:
            return [" OR ".join(f'"{t}"' for t in titles)]
        return titles

    @property
    def exclude_companies(self) -> list[str]:
        return [c.lower() for c in self.raw.get("exclude_companies", [])]

    # ---- who is a good lead (all of this goes into the AI prompt) ----
    @property
    def my_offer(self) -> str:
        return _text(self.raw.get("my_offer"))

    @property
    def ideal_customer(self) -> str:
        return _text(self.raw.get("ideal_customer"))

    @property
    def skip_if(self) -> list[str]:
        return [_text(x) for x in self.raw.get("skip_if") or [] if _text(x)]

    @property
    def job_must_be(self) -> str:
        return _text(self.raw.get("job_must_be"))

    @property
    def size_min(self) -> int:
        return int(self.raw.get("company_size", {}).get("min", 10))

    @property
    def size_max(self) -> int:
        return int(self.raw.get("company_size", {}).get("max", 500))

    @property
    def min_score(self) -> int:
        return int(self.raw.get("min_score", 55))

    @property
    def min_gtm_fit(self) -> int:
        """Skip a company when the AI's fit rating (0-10) is below this, whatever its other points."""
        return int(self.raw.get("min_gtm_fit", 6))

    # ---- AI model (any OpenAI-compatible API) ----
    @property
    def llm(self) -> dict:
        cfg = self.raw.get("llm") or {}
        return {"model": cfg.get("model", "gpt-4o-mini"),
                "base_url": str(cfg.get("base_url", "https://api.openai.com/v1")).rstrip("/"),
                "reasoning_effort": cfg.get("reasoning_effort", "")}

    # ---- decision makers ----
    @property
    def contacts(self) -> dict:
        cfg = self.raw.get("contacts") or {}
        return {"actor": cfg.get("actor", "b2bsearch/domain-to-decision-makers"),
                "per_company": int(cfg.get("per_company", 4)),
                "roles": list(cfg.get("roles") or ["founder", "cxo", "vp", "director"])}

    @property
    def persona_keywords(self) -> dict:
        return self.raw.get("persona_keywords", {})

    @property
    def persona_brackets(self) -> list:
        return self.raw.get("persona_brackets", [])

    @property
    def reach_points(self) -> dict:
        return self.raw.get("reach_points") or {}


def load(path: str = "config.yaml") -> Settings:
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found. Run from the project folder.")
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    s = Settings(raw=raw)
    if not s.titles:
        raise SystemExit("No titles to search. Check search_families and title_families in config.yaml.")
    return s
