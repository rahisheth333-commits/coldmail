"""Email verifier: decides whether a candidate email is genuine.

Verification layers (cheapest first; stop as soon as something disqualifies):
  1. Syntax (regex)
  2. Disposable / throwaway domain blocklist
  3. MX record exists for the domain (DNS lookup, cached)
  4. Optional SMTP RCPT TO probe (off by default — many providers block it
     or return positive for any address)

The default "verified" bar = syntax OK + not disposable + domain has MX records.
That's the strongest signal you can get for free without sending real mail.
"""
from __future__ import annotations

import re
import socket
import smtplib
from typing import Literal

import dns.resolver
import dns.exception

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "tempmail.com", "10minutemail.com",
    "throwaway.email", "yopmail.com", "trashmail.com", "fakeinbox.com",
    "getnada.com", "maildrop.cc", "sharklasers.com", "dispostable.com",
    "tempmailo.com", "temp-mail.org", "mintemail.com", "spam4.me",
}

# Free webmail providers — valid mail, but not a strong "company" signal.
# We don't reject these; we just tag them so cold-outreach can deprioritise.
FREE_WEBMAIL = {
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com",
    "proton.me", "protonmail.com", "aol.com", "live.com", "msn.com",
}

_mx_cache: dict[str, list[str]] = {}


def syntax_ok(email: str) -> bool:
    return bool(EMAIL_RE.match(email or ""))


def domain_of(email: str) -> str:
    return email.split("@", 1)[1].lower() if "@" in email else ""


def is_disposable(domain: str) -> bool:
    return domain.lower() in DISPOSABLE_DOMAINS


def mx_records(domain: str) -> list[str]:
    """Return MX hosts sorted by priority. Empty list = no mail server."""
    d = domain.lower()
    if d in _mx_cache:
        return _mx_cache[d]
    try:
        answers = dns.resolver.resolve(d, "MX", lifetime=5.0)
        records = sorted(
            [(int(r.preference), str(r.exchange).rstrip(".")) for r in answers]
        )
        result = [host for _, host in records]
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN,
            dns.resolver.NoNameservers, dns.exception.Timeout, Exception):
        result = []
    _mx_cache[d] = result
    return result


def smtp_probe(email: str, mx_host: str, from_addr: str = "ping@example.com",
               timeout: float = 8.0) -> Literal["accepted", "rejected", "unknown"]:
    """Connect to MX, attempt RCPT TO, infer deliverability from server reply.

    Many corporate / Google Workspace servers return 'unknown' (catch-all,
    greylisting, or blocked probe). Treat 'unknown' as "still keep, but flag".
    """
    try:
        with smtplib.SMTP(mx_host, 25, timeout=timeout) as s:
            s.ehlo_or_helo_if_needed()
            s.mail(from_addr)
            code, _ = s.rcpt(email)
            if 200 <= code < 300:
                return "accepted"
            if 500 <= code < 600:
                return "rejected"
            return "unknown"
    except (smtplib.SMTPException, socket.error, OSError):
        return "unknown"


def verify(email: str, do_smtp_probe: bool = False) -> dict:
    """Return a dict describing the verification outcome.

    Keys: verified (bool), method (str), reason (str), is_free_webmail (bool)
    """
    out = {"verified": False, "method": "none", "reason": "",
           "is_free_webmail": False}

    if not syntax_ok(email):
        out["reason"] = "bad_syntax"
        return out

    d = domain_of(email)
    if is_disposable(d):
        out["reason"] = "disposable_domain"
        return out

    out["is_free_webmail"] = d in FREE_WEBMAIL

    mx = mx_records(d)
    if not mx:
        out["reason"] = "no_mx"
        return out

    out["verified"] = True
    out["method"] = "mx"

    if do_smtp_probe and mx:
        result = smtp_probe(email, mx[0])
        if result == "rejected":
            out["verified"] = False
            out["method"] = "smtp"
            out["reason"] = "smtp_rejected"
        elif result == "accepted":
            out["method"] = "mx+smtp"

    return out
