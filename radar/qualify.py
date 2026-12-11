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


def describe(c: Company, s) -> None:
    """Get text for the LLM: newest LinkedIn job description, else the homepage."""
    from .sources import linkedin
    li_jobs = sorted((j for j in c.jobs if j.job_id), key=lambda j: j.posted, reverse=True)
    if li_jobs and not c.description:          # Apify may already have given us the description
        c.description = linkedin.job_description(li_jobs[0].job_id)
    if not c.description:
        c.website = c.website or find_website(c.name, s.serper_key)
        c.description = homepage_text(c.website)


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


PROMPT = """You are a company qualification engine for a GTM automation freelancer.

Your job is to determine whether a company is a good potential client for this offer:

OFFER: {offer}

COMPANY: {name}
HIRING SIGNAL: {signal}
COMPANY / JOB DESCRIPTION: {text}

Evaluate the company's actual business model, customers, and likely sales acquisition method. Do not confuse being B2B with being a good GTM fit.

## CLASSIFICATION RULES

1. B2B: Does the company primarily sell products or services to other businesses?

2. Sales-led: Does winning customers likely involve a dedicated sales team, prospecting, sales conversations, or account executives? Hiring SDR/BDR/Inside Sales is evidence, but not proof of outbound selling.

3. Staffing: TRUE if the company operates in staffing, recruitment, manpower supply, outsourcing, BPO, call centers, or job portals. ALWAYS REJECT these companies, even if they hire their own salespeople.

4. Consumer: TRUE if the primary business sells to individuals for personal use, including students, home buyers, patients, shoppers, borrowers, or insurance customers. A company being B2B does not automatically make it a good fit.

5. Sales role: Read the JOB itself, not just its title. TRUE if the job's main work is winning NEW business customers: prospecting, lead generation, cold calling or emailing companies, booking meetings or demos, inside sales, or business development (titles like SDR, BDR, BDE, Inside Sales Executive, Lead Generation Executive often mean this). FALSE if the job is mainly customer support, voice or chat process work, account servicing only, collections, admissions or student counselling, retail or walk-in sales, field visits to shops, or not a sales job at all.

## GTM FIT SCORING (0-10)

Score based on how useful outbound sales automation would be for this company's actual customer acquisition model.

9-10: Excellent fit.
B2B SaaS, software, technology products, or tech companies selling to businesses through repeatable outbound. Clear potential for SDRs to prospect, enrich accounts, identify decision makers, and book meetings.

7-8: Strong fit.
B2B agencies, IT services, consulting, or other business services firms that acquire clients through outbound prospecting and sales conversations.

5-6: Medium fit.
B2B manufacturing, trading, logistics, distribution, or similar businesses. They may have sales teams, but sales often depend on dealers, distributors, field representatives, relationships, or individual deals rather than repeatable SDR outbound.

3-4: Weak fit.
B2B companies with unclear customer acquisition methods, limited evidence of outbound, or business models where prospect research has limited value.

1-2: Poor fit.
Consumer-focused businesses, local services, retail, real estate, student-focused edtech, insurance, loans, or other businesses whose primary customers are individuals.

0: Staffing, recruitment, manpower, outsourcing, BPO, call centers, and job portals.

IMPORTANT SCORING RULES:
- Hiring SDR/BDR alone does not justify a high score.
- B2B alone does not justify a high score.
- A dedicated sales team alone does not justify a high score.
- Prioritise repeatable outbound to business decision makers.
- Give higher scores to companies where finding target accounts, identifying decision makers, verifying emails, and writing personalised outreach would directly help their sales team.
- When evidence is missing or ambiguous, score conservatively.
- Never assume a company uses cold email or cold calling without supporting evidence.
- Staffing businesses always receive gtm_fit 0.

## OUTPUT FIELD RULES

Return exactly one valid JSON object with these keys:

- is_b2b: boolean
- sales_led: boolean
- is_staffing: boolean
- is_consumer: boolean
- sales_role: boolean
- category: 2-4 words describing the actual business
- gtm_fit: integer from 0 to 10
- est_employees: integer or null. Only provide an estimate if the given text contains an explicit employee count or a clear size clue. Otherwise null.
- what_they_do: maximum 15 words describing what they sell.
- sells_to: maximum 12 words describing their actual buyers.
- fit_reason: maximum 20 words explaining the score.
- where_we_help: maximum 40 words describing ONE concrete automation that would help their sales team, tied to the hiring roles. If there is no meaningful fit, return "Not a suitable fit."

## DECISION EXAMPLES

Example 1:
Input: B2B SaaS company selling HR software to businesses. Hiring SDRs to prospect and book demos.
Output: gtm_fit = 10
Reason: Repeatable B2B outbound with clear opportunities for account research, contact enrichment, and personalised outreach.

Example 2:
Input: Plywood manufacturer selling sheets to contractors and dealers. Hiring regional sales executives.
Output: gtm_fit = 5
Reason: B2B business, but sales likely depend on distributors, field representatives, and established relationships.

Example 3:
Input: Edtech company selling online courses directly to students. Hiring inside sales executives.
Output: gtm_fit = 1
Reason: Consumer-facing sales to individual students, not outbound prospecting to business decision makers.

Example 4:
Input: Recruitment agency supplying IT professionals to other companies. Hiring BDRs.
Output: gtm_fit = 0
Reason: Staffing/recruitment business. Always reject regardless of its B2B model or hiring signals.

## FINAL INSTRUCTIONS

- Judge ONLY from the supplied company name, hiring signal, and text.
- Do not invent company facts, customers, employee counts, or sales processes.
- If something is not stated, use false for boolean fields unless the available evidence supports true. Use null for unknown employee counts.
- Keep all descriptions short, factual, and specific.
- Use plain English. No buzzwords.
- Ensure all JSON values have the correct types.
- Return exactly ONE JSON object. No markdown, explanations, comments, or text outside the JSON.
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


def _model_missing(body: str) -> bool:
    """True only when the provider says the MODEL itself doesn't exist (not just a rejected setting)."""
    b = (body or "").lower()
    return "model_not_found" in b or "does not exist" in b or "model not found" in b or "decommissioned" in b


def _openai_compatible(prompt: str, key: str, model: str, base_url: str) -> dict:
    """Groq, OpenAI and OpenRouter all speak the same chat format, so one function serves all three."""
    messages = [{"role": "user", "content": prompt}]
    extras, temp = {}, {"temperature": 0.1}
    if base_url == PROVIDERS["openai"]:
        extras, temp = {"reasoning_effort": "low"}, {}   # GPT-6 rejects temperature when it "thinks" at all
    elif "gpt-oss" in model:
        extras = {"reasoning_effort": "low"}       # less "thinking" = fewer tokens = cheaper / longer free quota
    elif "qwen" in model:
        extras = {"reasoning_format": "hidden"}
    attempts = [   # if a model rejects a setting (HTTP 400), try again with fewer settings
        {"model": model, "response_format": {"type": "json_object"}, "messages": messages, **temp, **extras},
        {"model": model, "response_format": {"type": "json_object"}, "messages": messages, **extras},
        {"model": model, "response_format": {"type": "json_object"}, "messages": messages},
        {"model": model, "messages": messages},
    ]
    for body in attempts:
        resp = SESSION.post(f"{base_url}/chat/completions", timeout=60,
                            headers={"Authorization": f"Bearer {key}"}, json=body)
        if resp.status_code != 400 or _model_missing(resp.text):
            break
        log.debug("  %s rejected a setting, retrying with fewer: %s", model, resp.text[:200])
    if resp.status_code >= 400:
        log.warning("  %s said HTTP %s: %s", model, resp.status_code, resp.text[:300])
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
                if code == 404 or (code == 400 and _model_missing(body)):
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


def _as_fit(value) -> int | None:
    """gtm_fit as a whole number 0-10. Models sometimes send "7" or 7.5; anything unreadable -> None."""
    try:
        return max(0, min(10, int(round(float(value)))))
    except (TypeError, ValueError):
        return None


def apply_verdict(company: Company, v: dict) -> None:
    if not isinstance(v, dict):           # never crash a run over one odd AI answer
        v = {}
    company.is_b2b = v.get("is_b2b")
    company.sales_led = v.get("sales_led")
    company.is_staffing = v.get("is_staffing")
    company.is_consumer = v.get("is_consumer")
    company.sales_role = v.get("sales_role") if isinstance(v.get("sales_role"), bool) else None
    company.category = str(v.get("category") or "")[:40]
    company.gtm_fit = _as_fit(v.get("gtm_fit"))
    company.what_they_do = v.get("what_they_do") or company.what_they_do
    company.fit_reason = v.get("fit_reason") or ""
    company.sells_to = v.get("sells_to") or ""
    company.where_we_help = v.get("where_we_help") or ""
    if company.size is None and isinstance(v.get("est_employees"), int):
        company.size = v["est_employees"]
