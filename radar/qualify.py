"""Qualify a company with an LLM: is it B2B? sales-led? a staffing firm? roughly how big?

Input text, in order of preference:
  1. The LinkedIn job description (free, already says a lot about the company)
  2. The company homepage (needs the website, found with one Google search)
The LLM's only job is turning messy text into 6 clean answers (JSON). Any cheap model works:
Gemini, Groq (free tier) or OpenRouter (free models). Pick with LLM_PROVIDER in .env.
"""

from __future__ import annotations

import json
import logging
import re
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
    "twitter.com", "x.com", "youtube.com", "wikipedia.org", "ambitionbox.com", "zaubacorp.com", "keka.com",
)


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


def homepage_text(url: str, max_chars: int = 3500) -> str:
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


PROMPT = """You qualify companies for B2B outbound. Answer ONLY with JSON:
{{"is_b2b": true/false, "sales_led": true/false, "is_staffing": true/false,
  "est_employees": <integer or null>,
  "what_they_do": "<max 15 words: what they sell>",
  "sells_to": "<max 12 words: who buys it, e.g. 'HR heads at mid-size US companies'>",
  "fit_reason": "<max 20 words: why they'd need outbound / pipeline help>",
  "where_we_help": "<max 40 words: the specific spot in THEIR sales process where my offer helps, tied to the roles they're hiring. Concrete, plain English, no buzzwords.>"}}

is_b2b: mainly sells to businesses.
sales_led: sells through a sales team (demos, SDRs, account executives), not only self-serve or consumer.
is_staffing: a recruitment/staffing/outsourcing firm posting this job FOR a client (not hiring for itself).
est_employees: only if the text gives a clue, else null.

My offer: {offer}

Company: {name}
Roles they're hiring: {signal}
Text: {text}
"""


def _parse_json(text: str) -> dict:
    """Models sometimes wrap JSON in ```json fences; strip them before parsing."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    return json.loads(text)


def _gemini(prompt: str, key: str, model: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1}}
    resp = SESSION.post(url, params={"key": key}, json=body, timeout=60)
    resp.raise_for_status()
    return _parse_json(resp.json()["candidates"][0]["content"]["parts"][0]["text"])


def _openai_compatible(prompt: str, key: str, model: str, base_url: str) -> dict:
    """Groq and OpenRouter both speak the OpenAI chat format, so one function serves both."""
    resp = SESSION.post(f"{base_url}/chat/completions", timeout=60,
                        headers={"Authorization": f"Bearer {key}"},
                        json={"model": model, "temperature": 0.1,
                              "response_format": {"type": "json_object"},
                              "messages": [{"role": "user", "content": prompt}]})
    resp.raise_for_status()
    return _parse_json(resp.json()["choices"][0]["message"]["content"])


PROVIDERS = {   # name -> (base_url or None for Gemini)
    "gemini": None,
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


_LLM_DISABLED = {"reason": ""}     # set once the key is rejected, so we don't repeat the same error 100 times


def ask_llm(company: Company, settings) -> dict:
    """Ask the configured LLM (LLM_PROVIDER in .env). {} if no key, no text, or any failure."""
    provider, key, model = settings.llm_provider, settings.llm_key, settings.llm_model
    if _LLM_DISABLED["reason"] or not key or not company.description or provider not in PROVIDERS:
        return {}
    prompt = PROMPT.format(name=company.name, signal=company.signal, text=company.description,
                           offer=getattr(settings, "my_offer", "") or "B2B outbound and sales automation")
    try:
        if provider == "gemini":
            return _gemini(prompt, key, model)
        return _openai_compatible(prompt, key, model, PROVIDERS[provider])
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        if code in (401, 403):
            _LLM_DISABLED["reason"] = f"{provider} rejected the API key (HTTP {code})"
            log.error("%s. Check the %s_API_KEY line in .env (no quotes, no spaces). "
                      "Continuing WITHOUT AI qualification for this run.", _LLM_DISABLED["reason"], provider.upper())
        else:
            log.warning("LLM (%s) failed for %s: %s", provider, company.name, exc)
        return {}
    except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
        log.warning("LLM (%s) failed for %s: %s", provider, company.name, exc)
        return {}


def apply_verdict(company: Company, v: dict) -> None:
    company.is_b2b = v.get("is_b2b")
    company.sales_led = v.get("sales_led")
    company.is_staffing = v.get("is_staffing")
    company.what_they_do = v.get("what_they_do") or company.what_they_do
    company.fit_reason = v.get("fit_reason") or ""
    company.sells_to = v.get("sells_to") or ""
    company.where_we_help = v.get("where_we_help") or ""
    if company.size is None and isinstance(v.get("est_employees"), int):
        company.size = v["est_employees"]
