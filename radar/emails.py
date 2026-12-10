"""Stage 2: EMAIL WATERFALL. Tries cheap/free steps first and stops at the first good answer.

  0. Domain check     Does the company's domain have an MX record (a mail server)? If not, stop.
  1. Hunter finder    (if HUNTER_API_KEY)  name + domain -> email + confidence. 1 credit.
  2. Apollo match     (if APOLLO_API_KEY)  name + domain -> email if Apollo has it.
  3. Web pattern      Google "@domain" -> real addresses on the web -> learn the company's pattern
                      (e.g. first.last) -> apply it to our person.
  4. Pattern guesses  Build the most common patterns. If HUNTER_API_KEY is set, VERIFY them one by one
                      (0.5 credit each) and keep the first one the mail server accepts.

Why not "test 100 patterns with MX"? MX only proves the DOMAIN takes mail, so all 100 would pass.
Only an inbox verifier (step 4 / Hunter) can tell which single address is real.

Every result gets a confidence label:  verified | likely | catch-all | guess | none
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass

import requests

from .http import SESSION, TIMEOUT
from .search import google

log = logging.getLogger(__name__)

PATTERNS = {                      # name -> template. f=first, l=last, fi/li = initials
    "first": "{f}",
    "first.last": "{f}.{l}",
    "firstlast": "{f}{l}",
    "flast": "{fi}{l}",
    "first_last": "{f}_{l}",
    "firstl": "{f}{li}",
    "f.last": "{fi}.{l}",
    "last": "{l}",
}
GUESS_ORDER = ["first", "first.last", "flast", "firstlast"]   # most common at startups, tried in this order
GENERIC_INBOXES = {"info", "sales", "hello", "contact", "support", "careers", "hr", "jobs", "admin", "team",
                   "press", "privacy", "billing", "noreply", "no-reply", "help", "marketing", "office", "legal"}


@dataclass
class EmailResult:
    email: str = ""
    source: str = ""
    confidence: str = "none"


def split_name(full: str) -> tuple[str, str]:
    parts = [re.sub(r"[^a-z]", "", p.lower()) for p in full.split()]
    parts = [p for p in parts if p]
    if not parts:
        return "", ""
    return parts[0], (parts[-1] if len(parts) > 1 else "")


def render(pattern: str, first: str, last: str) -> str:
    if "{l}" in PATTERNS[pattern] or "{li}" in PATTERNS[pattern]:
        if not last:
            return ""
    return PATTERNS[pattern].format(f=first, l=last, fi=first[:1], li=last[:1])


def has_mx(domain: str) -> bool:
    try:
        import dns.resolver

        return bool(dns.resolver.resolve(domain, "MX", lifetime=5))
    except Exception:  # noqa: BLE001
        return False


# ---------- step 1: Hunter ----------

def hunter_find(first: str, last: str, domain: str, key: str) -> EmailResult:
    if not key:
        return EmailResult()
    try:
        r = SESSION.get("https://api.hunter.io/v2/email-finder", timeout=TIMEOUT,
                        params={"domain": domain, "first_name": first, "last_name": last, "api_key": key})
        r.raise_for_status()
        d = r.json().get("data") or {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("Hunter finder failed: %s", exc)
        return EmailResult()
    if not d.get("email"):
        return EmailResult()
    status = (d.get("verification") or {}).get("status")
    conf = "verified" if status == "valid" else "likely" if (d.get("score") or 0) >= 70 else "guess"
    return EmailResult(d["email"], "hunter", conf)


def hunter_verify(email: str, key: str) -> str:
    """-> 'valid' | 'invalid' | 'accept_all' | 'unknown' ... ('' if no key / error)."""
    if not key:
        return ""
    try:
        r = SESSION.get("https://api.hunter.io/v2/email-verifier", timeout=TIMEOUT,
                        params={"email": email, "api_key": key})
        r.raise_for_status()
        return (r.json().get("data") or {}).get("status", "")
    except (requests.RequestException, ValueError) as exc:
        log.warning("Hunter verify failed: %s", exc)
        return ""


# ---------- step 2: Apollo ----------

def apollo_match(first: str, last: str, domain: str, key: str) -> EmailResult:
    if not key:
        return EmailResult()
    try:
        r = SESSION.post("https://api.apollo.io/api/v1/people/match", timeout=TIMEOUT,
                         headers={"x-api-key": key, "Content-Type": "application/json"},
                         json={"first_name": first, "last_name": last, "domain": domain})
        r.raise_for_status()
        p = r.json().get("person") or {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("Apollo failed: %s", exc)
        return EmailResult()
    email = p.get("email") or ""
    if not email or "not_unlocked" in email:
        return EmailResult()
    return EmailResult(email, "apollo", "verified" if p.get("email_status") == "verified" else "likely")


# ---------- step 3: learn the pattern from the web ----------

def classify_local(local: str) -> str | None:
    """Guess which pattern produced a local part like 'priya.sharma' -> 'first.last'."""
    if local in GENERIC_INBOXES:
        return None
    if re.fullmatch(r"[a-z]+\.[a-z]{2,}", local):
        return "first.last"
    if re.fullmatch(r"[a-z]\.[a-z]{2,}", local):
        return "f.last"
    if re.fullmatch(r"[a-z]+_[a-z]+", local):
        return "first_last"
    if re.fullmatch(r"[a-z]{2,12}", local):
        return "first"            # could also be flast/firstlast; 'first' is the safest single guess
    return None


def web_pattern(domain: str, serper_key: str) -> str | None:
    if not serper_key:
        return None
    found = Counter()
    rx = re.compile(rf"([a-z0-9._%+-]+)@{re.escape(domain)}", re.I)
    for r in google(f'"@{domain}"', serper_key, num=20):
        for local in rx.findall(f"{r.get('title', '')} {r.get('snippet', '')}"):
            p = classify_local(local.lower())
            if p:
                found[p] += 1
    return found.most_common(1)[0][0] if found else None


# ---------- the waterfall ----------

def find_email(full_name: str, domain: str, settings) -> EmailResult:
    first, last = split_name(full_name)
    if not first or not domain:
        return EmailResult(source="missing name or domain")
    if not has_mx(domain):
        return EmailResult(source="domain has no mail server")

    for step in (lambda: hunter_find(first, last, domain, settings.hunter_key),
                 lambda: apollo_match(first, last, domain, settings.apollo_key)):
        res = step()
        if res.email:
            return res

    learned = web_pattern(domain, settings.serper_key)
    candidates = ([learned] if learned else []) + [p for p in GUESS_ORDER if p != learned]
    emails = [e for e in (render(p, first, last) for p in candidates) if e]

    rejected = 0
    if settings.hunter_key:                                  # verify top guesses, stop at first accepted
        for local in emails[:3]:
            status = hunter_verify(f"{local}@{domain}", settings.hunter_key)
            if status == "valid":
                return EmailResult(f"{local}@{domain}", "pattern + verifier", "verified")
            if status == "accept_all":
                # Server says yes to everything, so it can't confirm. Keep the best guess.
                return EmailResult(f"{emails[0]}@{domain}", "pattern (catch-all domain)", "catch-all")
            if status == "invalid":
                rejected += 1
    if rejected == min(3, len(emails)) and rejected:
        return EmailResult("", f"verifier rejected top {rejected} patterns", "none")

    if learned:
        return EmailResult(f"{emails[0]}@{domain}", f"web pattern ({learned})", "likely")
    return EmailResult(f"{emails[0]}@{domain}", "pattern guess (first@)", "guess")
