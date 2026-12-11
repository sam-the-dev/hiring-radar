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
    """Models sometimes wrap JSON in ```json fences or add <think> notes; strip them before parsing."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    data = json.loads(text)
    if isinstance(data, list):            # some models wrap the answer in [ ... ]: take the first answer
        data = next((d for d in data if isinstance(d, dict)), {})
    return data if isinstance(data, dict) else {}


def _gemini(prompt: str, key: str, model: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1}}
    resp = SESSION.post(url, params={"key": key}, json=body, timeout=60)
    resp.raise_for_status()
    return _parse_json(resp.json()["candidates"][0]["content"]["parts"][0]["text"])


def _openai_compatible(prompt: str, key: str, model: str, base_url: str) -> dict:
    """Groq, OpenAI and OpenRouter all speak the same chat format, so one function serves all three."""
    messages = [{"role": "user", "content": prompt}]
    extras = {}
    if "gpt-oss" in model or base_url == PROVIDERS["openai"]:
        extras = {"reasoning_effort": "low"}       # less "thinking" = fewer tokens = cheaper / longer free quota
    elif "qwen" in model:
        extras = {"reasoning_format": "hidden"}
    attempts = [   # if a model rejects a setting (HTTP 400), try again with fewer settings
        {"model": model, "temperature": 0.1, "response_format": {"type": "json_object"}, "messages": messages, **extras},
        {"model": model, "response_format": {"type": "json_object"}, "messages": messages},
        {"model": model, "messages": messages},
    ]
    for body in attempts:
        resp = SESSION.post(f"{base_url}/chat/completions", timeout=60,
                            headers={"Authorization": f"Bearer {key}"}, json=body)
        if resp.status_code != 400 or "model" in resp.text.lower()[:300] and "not" in resp.text.lower()[:300]:
            break
    resp.raise_for_status()
    return _parse_json(resp.json()["choices"][0]["message"]["content"])


PROVIDERS = {   # name -> (base_url or None for Gemini)
    "gemini": None,
    "groq": "https://api.groq.com/openai/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


_LLM_DISABLED = {"reason": ""}     # set once EVERY provider's key was rejected
_BAD_KEYS: set[str] = set()        # providers whose key was rejected (401/403): skip them for the rest of the run
_OUT_OF_QUOTA = {"done": False}    # every model in the chain has used up today's free allowance
_EXHAUSTED: set[str] = set()       # models that hit their daily limit this run
MAX_TEXT_CHARS = 3000              # ~800 tokens; job descriptions can be 3x longer and the rest is fluff
SHORT_WAIT_LIMIT = 90              # Groq says "wait N seconds": wait if N is small, else move to the next model

# Free Groq models first, paid OpenAI last. Each Groq model has its OWN daily allowance (~200K tokens/day),
# so when one runs out we move to the next. Override with llm_models in config.yaml ("provider:model").
DEFAULT_MODEL_CHAIN = ["groq:openai/gpt-oss-120b", "groq:openai/gpt-oss-20b", "groq:qwen/qwen3.8-27b",
                       "openai:gpt-6-luna"]


def out_of_quota() -> bool:
    """True once every model has used up its free daily allowance. radar.py then stops and queues the rest."""
    return _OUT_OF_QUOTA["done"]


def _retry_after(resp) -> float:
    try:
        return float(resp.headers.get("retry-after", "0"))
    except (TypeError, ValueError):
        return 0.0


def model_chain(settings) -> list[tuple[str, str]]:
    """[(provider, model), ...] in the order to try them. Steps without a key in .env are left out."""
    if getattr(settings, "llm_model_override", ""):
        entries = [f"{settings.llm_provider}:{settings.llm_model_override}"]
    else:
        raw = getattr(settings, "raw", {}) or {}
        entries = list(raw.get("llm_models") or DEFAULT_MODEL_CHAIN)
    chain = []
    for e in entries:
        provider, _, model = str(e).partition(":")
        if not model or provider not in PROVIDERS:          # plain "model" -> provider from .env
            provider, model = settings.llm_provider, str(e)
        if _key(settings, provider):
            chain.append((provider, model))
    return chain


def _key(settings, provider: str) -> str:
    if hasattr(settings, "key_for"):
        return settings.key_for(provider)
    return getattr(settings, "llm_key", "") if provider == getattr(settings, "llm_provider", "") else ""


def ask_llm(company: Company, settings) -> dict:
    """Ask the AI about one company. {} if no key, no text, or any failure.
    Tries each (provider, model) in the chain: "slow down, wait 20s" -> we wait; "daily limit reached" or
    "out of credit" -> next model. All used up -> out_of_quota() turns True and radar.py parks the rest."""
    if _LLM_DISABLED["reason"] or _OUT_OF_QUOTA["done"] or not company.description:
        return {}
    chain = model_chain(settings)
    if not chain:
        return {}
    prompt = PROMPT.format(name=company.name, signal=company.signal, text=company.description[:MAX_TEXT_CHARS],
                           offer=getattr(settings, "my_offer", "") or "B2B outbound and sales automation")
    for provider, model in chain:
        step = f"{provider}:{model}"
        if step in _EXHAUSTED or provider in _BAD_KEYS:
            continue
        key = _key(settings, provider)
        for _ in range(4):
            try:
                if provider == "gemini":
                    return _gemini(prompt, key, model)
                return _openai_compatible(prompt, key, model, PROVIDERS[provider])
            except requests.HTTPError as exc:
                resp = exc.response
                code = resp.status_code if resp is not None else 0
                body = (resp.text if resp is not None else "").lower()
                if code in (401, 403):
                    _BAD_KEYS.add(provider)
                    log.error("%s rejected the API key (HTTP %s). Check the %s_API_KEY line in .env "
                              "(no quotes, no spaces). Trying the next AI in the list.", provider, code,
                              provider.upper())
                    break
                if code == 429 and ("quota" in body or "billing" in body or "credit" in body):
                    _EXHAUSTED.add(step)    # paid account out of money (OpenAI says "insufficient_quota")
                    log.warning("  %s is out of credit. Switching to the next AI.", step)
                    break
                if code == 429:
                    wait = _retry_after(resp)
                    if 0 < wait <= SHORT_WAIT_LIMIT:
                        log.info("  AI says slow down: waiting %.0fs", wait)
                        time.sleep(wait + 1)
                        continue
                    if wait == 0:          # no hint: short pause, then try again
                        time.sleep(15)
                        continue
                    _EXHAUSTED.add(step)
                    log.warning("  AI model %s used up its daily limit. Switching to the next one.", step)
                    break
                if code in (400, 404) and "model" in body:
                    _EXHAUSTED.add(step)   # model renamed/retired: skip it
                    log.warning("  AI model %s is not available (%s). Skipping it.", step, code)
                    break
                log.warning("LLM (%s) failed for %s: %s", step, company.name, exc)
                return {}
            except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
                log.warning("LLM (%s) failed for %s: %s", step, company.name, exc)
                return {}
        else:
            _EXHAUSTED.add(step)           # kept being told to slow down; try the next model
    if all(p in _BAD_KEYS for p, _ in chain):
        _LLM_DISABLED["reason"] = "every AI key was rejected"
        log.error("Every AI key was rejected. Continuing WITHOUT AI qualification for this run.")
        return {}
    _OUT_OF_QUOTA["done"] = True
    log.warning("All AI models are used up for today. The remaining companies wait for the next run.")
    return {}


def apply_verdict(company: Company, v: dict) -> None:
    if not isinstance(v, dict):           # never crash a run over one odd AI answer
        v = {}
    company.is_b2b = v.get("is_b2b")
    company.sales_led = v.get("sales_led")
    company.is_staffing = v.get("is_staffing")
    company.what_they_do = v.get("what_they_do") or company.what_they_do
    company.fit_reason = v.get("fit_reason") or ""
    company.sells_to = v.get("sells_to") or ""
    company.where_we_help = v.get("where_we_help") or ""
    if company.size is None and isinstance(v.get("est_employees"), int):
        company.size = v["est_employees"]
