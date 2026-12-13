"""Qualify a company with an AI model: is it a good customer for YOUR offer?

The rules (your offer, your ideal customer, what to always skip, what counts as a real hiring post) live in
config.yaml, not here. This file only:
  1. builds the text the AI reads: the company's LinkedIn About + industry + the job post
     (falls back to the company homepage when LinkedIn gave nothing),
  2. asks any OpenAI-compatible API (OpenAI, Groq, OpenRouter...) for a fixed-shape JSON answer, and
  3. copies that answer onto the Company.
"""

from __future__ import annotations

import json
import logging
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

from .http import SESSION, TIMEOUT
from .models import Company
from .search import google

log = logging.getLogger(__name__)

NOT_COMPANY_SITES = (
    "linkedin.com", "lever.co", "greenhouse.io", "ashbyhq.com", "glassdoor", "indeed", "naukri",
    "wellfound.com", "crunchbase.com", "tracxn.com", "ycombinator.com", "facebook.com", "instagram.com",
    "twitter.com", "x.com", "youtube.com", "wikipedia.org", "ambitionbox.com", "zaubacorp.com",
)
ABOUT_CHARS = 1500       # company About text sent to the AI
JOB_CHARS = 1500         # job post text sent to the AI


class LLMUnavailable(Exception):
    """The AI key was rejected or the account is out of credit. Nothing more can be qualified this run."""


# ---------- the text the AI reads ----------

def find_website(name: str, serper_key: str) -> str:
    """One Google search: '<name> official website' -> first result that isn't a directory or job site."""
    if not serper_key:
        return ""
    for r in google(f"{name} official website", serper_key, num=5):
        host = urlparse(r.get("link", "")).netloc.lower()
        if host and not any(bad in host for bad in NOT_COMPANY_SITES):
            return f"https://{host}"
    return ""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def homepage_text(url: str, max_chars: int = 3000) -> str:
    if not url:
        return ""
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException:
        return ""
    p = _TextExtractor()
    p.feed(resp.text)
    return re.sub(r"\s+", " ", " ".join(p.parts))[:max_chars]


def build_text(c: Company) -> str:
    """Everything the AI should read about one company. Empty string = nothing to judge from."""
    parts = []
    if c.industries:
        parts.append(f"INDUSTRY: {c.industries}")
    if c.about:
        parts.append(f"ABOUT THE COMPANY: {c.about[:ABOUT_CHARS]}")
    if c.description:
        parts.append(f"JOB POST / PAGE TEXT: {c.description[:JOB_CHARS]}")
    return "\n".join(parts)


def describe(c: Company, serper_key: str) -> None:
    """If LinkedIn gave us no About and no job text, read the company homepage instead."""
    if c.about or c.description:
        return
    c.website = c.website or find_website(c.name, serper_key)
    c.description = homepage_text(c.website)


# ---------- the AI call ----------

PROMPT = """You qualify companies for a seller. Decide how good a potential customer this company is.

THE SELLER'S OFFER: {offer}

A GOOD CUSTOMER LOOKS LIKE: {ideal_customer}

ALWAYS SKIP (set skip=true, gtm_fit=0, and name the rule in skip_reason):
{skip_rules}

THE HIRING POST COUNTS (role_match=true) WHEN: {job_must_be}
Read the job itself, not just its title.

COMPANY: {name}
HIRING SIGNAL: {signal}
{text}

## FIT RATING (gtm_fit, 0 to 10)
How much would the seller's offer help THIS company, judged from how it really wins customers?
9-10: Matches the good-customer description closely, and the offer would clearly help the team that is hiring.
7-8: Strong match with small gaps.
5-6: Partial match. Plausible, but the business model or buying process only partly fits.
3-4: Weak. It is unclear how they win customers, or there is little evidence the offer helps.
1-2: Poor. Mostly outside the good-customer description.
0: Matches a skip rule.

Scoring rules:
- Hiring alone does not justify a high score.
- When evidence is missing or ambiguous, score conservatively.
- Judge ONLY from the text above. Do not invent customers, employee counts or sales methods.
- est_employees: only give a number if the text states a count or a clear size clue, else null.
- Keep descriptions short, factual and in plain English. No buzzwords.

Answer with the JSON object only. Limits: what_they_do 15 words, sells_to 12 words, fit_reason 20 words,
where_we_help 40 words (ONE concrete way the offer helps, tied to the hiring post; "Not a suitable fit." if none),
skip_reason 10 words (empty string if skip is false), category 2-4 words."""

SCHEMA = {
    "type": "object",
    "properties": {
        "skip": {"type": "boolean"}, "skip_reason": {"type": "string"}, "role_match": {"type": "boolean"},
        "category": {"type": "string"}, "gtm_fit": {"type": "integer"},
        "est_employees": {"type": ["integer", "null"]},
        "what_they_do": {"type": "string"}, "sells_to": {"type": "string"},
        "fit_reason": {"type": "string"}, "where_we_help": {"type": "string"},
    },
    "required": ["skip", "skip_reason", "role_match", "category", "gtm_fit", "est_employees",
                 "what_they_do", "sells_to", "fit_reason", "where_we_help"],
    "additionalProperties": False,
}


def build_prompt(c: Company, s) -> str:
    rules = "\n".join(f"- {r}" for r in s.skip_if) or "- (none)"
    return PROMPT.format(offer=s.my_offer or "(not described)", ideal_customer=s.ideal_customer or "(not described)",
                         skip_rules=rules, job_must_be=s.job_must_be or "any job",
                         name=c.name, signal=c.signal, text=build_text(c))


def classify(c: Company, s) -> dict:
    """Ask the AI about one company. Returns the answer dict, or {} when this one call failed (the company is
    then left alone and tried again on the next run). Raises LLMUnavailable when the key is rejected or the
    account is out of credit, because every later call would fail the same way."""
    if not s.llm_key:
        raise LLMUnavailable("no AI key: set LLM_API_KEY (or OPENAI_API_KEY) in .env")
    cfg = s.llm
    body = {"model": cfg["model"], "messages": [{"role": "user", "content": build_prompt(c, s)}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "verdict", "strict": True, "schema": SCHEMA}}}
    if cfg["reasoning_effort"]:
        body["reasoning_effort"] = cfg["reasoning_effort"]
    for attempt in range(3):
        try:
            resp = SESSION.post(f"{cfg['base_url']}/chat/completions", json=body, timeout=60,
                                headers={"Authorization": f"Bearer {s.llm_key}"})
        except requests.RequestException as exc:
            log.warning("AI call failed for %s: %s", c.name, exc)
            time.sleep(5)
            continue
        if resp.status_code in (401, 403):
            raise LLMUnavailable(f"the AI key was rejected (HTTP {resp.status_code})")
        if resp.status_code == 429:
            if any(w in resp.text.lower() for w in ("insufficient_quota", "billing", "credit")):
                raise LLMUnavailable("the AI account is out of credit")
            try:
                wait = float(resp.headers.get("retry-after", "0"))
            except ValueError:
                wait = 0
            time.sleep(min(wait or 15 * (attempt + 1), 60))
            continue
        if resp.status_code >= 400:
            log.warning("AI said HTTP %s for %s: %s", resp.status_code, c.name, resp.text[:300])
            return {}
        try:
            data = json.loads(resp.json()["choices"][0]["message"]["content"])
            return data if isinstance(data, dict) else {}
        except (KeyError, IndexError, ValueError):
            log.warning("AI sent an unreadable answer for %s", c.name)
            return {}
    return {}


def apply_verdict(c: Company, v: dict) -> None:
    c.skip = v.get("skip") is True
    c.skip_reason = str(v.get("skip_reason") or "")[:80]
    c.role_match = v.get("role_match") if isinstance(v.get("role_match"), bool) else None
    c.category = str(v.get("category") or "")[:40]
    try:
        c.gtm_fit = max(0, min(10, int(round(float(v.get("gtm_fit"))))))
    except (TypeError, ValueError):
        c.gtm_fit = None
    c.what_they_do = v.get("what_they_do") or c.what_they_do
    c.fit_reason = v.get("fit_reason") or ""
    c.sells_to = v.get("sells_to") or ""
    c.where_we_help = v.get("where_we_help") or ""
    if c.size is None and isinstance(v.get("est_employees"), int):
        c.size = v["est_employees"]
