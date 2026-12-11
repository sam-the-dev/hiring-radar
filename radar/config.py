"""Settings = config.yaml (what to search) + .env (secret keys)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml
from dotenv import load_dotenv

load_dotenv()


# Other spellings of the same place, so "Gurgaon" in a job board still matches "Gurugram".
CITY_ALIASES = {
    "gurugram": ["gurgaon"], "gurgaon": ["gurugram"],
    "delhi": ["new delhi", "delhi ncr", "ncr", "noida", "faridabad"], "new delhi": ["delhi", "delhi ncr", "ncr"],
    "mohali": ["sahibzada ajit singh nagar", "sas nagar"], "chandigarh": ["panchkula", "tricity"],
    "bengaluru": ["bangalore"], "bangalore": ["bengaluru"], "mumbai": ["bombay"],
}


@dataclass
class Settings:
    raw: dict                                   # the whole config.yaml, for less-used options

    # Keys from .env (never hard-coded, never committed)
    serper_key: str = field(default_factory=lambda: os.getenv("SERPER_API_KEY", ""))
    # LLM: gemini | groq | openrouter. Groq and OpenRouter have free tiers with no prepayment.
    llm_provider: str = field(default_factory=lambda: os.getenv("LLM_PROVIDER", "groq").lower())
    gemini_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    groq_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", ""))
    openrouter_key: str = field(default_factory=lambda: os.getenv("OPENROUTER_API_KEY", ""))
    openai_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))
    llm_model_override: str = field(default_factory=lambda: os.getenv("LLM_MODEL", ""))
    apify_token: str = field(default_factory=lambda: os.getenv("APIFY_TOKEN", ""))
    hunter_key: str = field(default_factory=lambda: os.getenv("HUNTER_API_KEY", ""))
    apollo_key: str = field(default_factory=lambda: os.getenv("APOLLO_API_KEY", ""))
    sheet_id: str = field(default_factory=lambda: os.getenv("GOOGLE_SHEET_ID", ""))
    google_creds: str = field(default_factory=lambda: os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json"))
    csv_path: str = "output/leads.csv"

    DEFAULT_MODELS = {"gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-120b",
                      "openrouter": "openrouter/free"}

    def key_for(self, provider: str) -> str:
        return {"gemini": self.gemini_key, "groq": self.groq_key, "openai": self.openai_key,
                "openrouter": self.openrouter_key}.get(provider, "")

    @property
    def llm_key(self) -> str:
        return self.key_for(self.llm_provider)

    @property
    def llm_model(self) -> str:
        return self.llm_model_override or self.DEFAULT_MODELS.get(self.llm_provider, "")

    # ---- convenient views of config.yaml ----
    @property
    def location(self) -> str:
        return self.raw.get("location", "India")

    @property
    def locations(self) -> list[str]:
        """Cities to search (LinkedIn spelling). Falls back to the single 'location'."""
        locs = [str(x).strip() for x in self.raw.get("locations") or [] if str(x).strip()]
        return locs or [self.location]

    @property
    def place_words(self) -> list[str]:
        """Words that mean 'one of my cities' in a job's location text (job boards, YC).
        'Gurugram, Haryana, India' -> gurugram + gurgaon, and so on."""
        words: list[str] = []
        for loc in self.locations:
            city = loc.split(",")[0].strip().lower()
            words += [city] + CITY_ALIASES.get(city, [])
        return list(dict.fromkeys(words))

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
        """First, cheap job-title check (before any AI). title_must_match in config.yaml:
        true  = title must contain one of your exact titles (strict)
        loose = title must contain any sales-ish word from title_keywords (the AI then reads the job description)
        false = keep every job"""
        from .sources.ats import title_matches
        mode = str(self.raw.get("title_must_match", "loose")).lower()
        if mode in ("false", "no", "off"):
            return True
        if mode == "loose":
            return title_matches(title, self.titles + list(self.raw.get("title_keywords") or []))
        return title_matches(title, self.titles)

    @property
    def sources(self) -> dict:
        return self.raw.get("sources", {"linkedin": True, "ats": True, "yc": False})

    @property
    def exclude_companies(self) -> list[str]:
        return [c.lower() for c in self.raw.get("exclude_companies", [])]

    @property
    def search_terms(self) -> list[str]:
        """What we type into LinkedIn's search box. boolean_search -> one combined search."""
        return self.search_terms_for(self.posted_within_days)

    def search_terms_for(self, days: int) -> list[str]:
        """boolean_search: true | false | auto. auto = one OR-search for short windows (daily runs),
        one search per title for long ones (LinkedIn shows max ~1,000 jobs per search)."""
        titles = self.titles
        mode = self.raw.get("boolean_search", "auto")
        use = (days <= 7) if str(mode).lower() == "auto" else bool(mode)
        if use and len(titles) > 1:
            return [" OR ".join(f'"{t}"' for t in titles)]
        return titles

    @property
    def my_offer(self) -> str:
        return " ".join(str(self.raw.get("my_offer", "")).split())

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
        """Skip a company when the AI's gtm_fit (0-10) is below this, whatever its other points."""
        return int(self.raw.get("min_gtm_fit", 6))


def load(path: str = "config.yaml") -> Settings:
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found. Run from the project folder.")
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    s = Settings(raw=raw)
    if not s.titles:
        raise SystemExit("No titles to search. Check search_families and title_families in config.yaml.")
    return s
