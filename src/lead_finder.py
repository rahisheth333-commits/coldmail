"""Discover startup leads from multiple sources.

Each source returns a list of `Lead` dicts:
    {email, company, domain, first_name, last_name, role, source}

Sources implemented:
- YCombinator public directory (HTML)
- Product Hunt recent launches (HTML)
- Direct website scraping for contact emails
- Hunter.io domain search API (optional)
- Email pattern guessing (last resort)
- Static target files in ./targets/*.txt  (one domain per line)

The top-level `discover_until()` runs sources iteratively, verifies every
candidate, and stops as soon as N verified leads have been added.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator
from urllib.parse import urljoin, urlparse

import requests
import tldextract
from bs4 import BeautifulSoup

from . import verifier as _verifier

UA = "Mozilla/5.0 (compatible; ColdMailBot/1.0; +https://example.com/bot)"
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BAD_LOCAL = {"noreply", "no-reply", "donotreply", "support", "press", "abuse", "postmaster",
             "privacy", "security", "legal", "jobs", "careers", "wordpress"}


@dataclass
class Lead:
    email: str
    company: str | None = None
    domain: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    role: str | None = None
    source: str | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


def _get(url: str, timeout: int = 15) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200 and r.text:
            return r.text
    except requests.RequestException:
        return None
    return None


def _domain_of(url_or_email: str) -> str | None:
    s = url_or_email.strip()
    if "@" in s:
        return s.split("@", 1)[1].lower()
    ext = tldextract.extract(s)
    if not ext.domain:
        return None
    return f"{ext.domain}.{ext.suffix}".lower() if ext.suffix else ext.domain.lower()


def _clean_emails(text: str, domain_filter: str | None = None) -> set[str]:
    found = set()
    for raw in EMAIL_RE.findall(text or ""):
        e = raw.lower().strip(".,;:)(<>\"'")
        local = e.split("@", 1)[0]
        if any(local.startswith(b) or local == b for b in BAD_LOCAL):
            continue
        # filter out asset filenames mistaken for emails
        if any(e.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        if domain_filter and not e.endswith("@" + domain_filter) and not e.endswith("." + domain_filter):
            continue
        found.add(e)
    return found


# --------------------------------------------------------------------------
# Source 1: Website scraping (homepage + contact/about pages)
# --------------------------------------------------------------------------
def scrape_website_for_emails(start_url: str, max_pages: int = 6) -> list[Lead]:
    """Crawl a small set of likely-contact pages on a single domain."""
    base = start_url if start_url.startswith("http") else "https://" + start_url
    domain = _domain_of(base)
    if not domain:
        return []

    home_html = _get(base)
    if not home_html:
        return []

    candidates = {base}
    soup = BeautifulSoup(home_html, "lxml")
    for a in soup.find_all("a", href=True):
        href = a["href"].lower()
        if any(k in href for k in ("contact", "about", "team", "founders", "company")):
            candidates.add(urljoin(base, a["href"]))
        if len(candidates) >= max_pages:
            break

    emails: set[str] = set()
    for url in list(candidates)[:max_pages]:
        html = _get(url) or ""
        emails.update(_clean_emails(html, domain_filter=domain))

    company_guess = _company_name_from_html(home_html) or domain.split(".")[0].title()
    return [Lead(email=e, company=company_guess, domain=domain, source="website")
            for e in emails]


def _company_name_from_html(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    og = soup.find("meta", property="og:site_name")
    if og and og.get("content"):
        return og["content"].strip()
    if soup.title and soup.title.string:
        # Often "Company - tagline" or "Company | tagline"
        return re.split(r"[\|\-–—]", soup.title.string)[0].strip()
    return None


# --------------------------------------------------------------------------
# Source 2: Y Combinator directory
# --------------------------------------------------------------------------
def yc_directory(query: str = "", limit: int = 25) -> list[Lead]:
    """Fetch YC companies from the public directory and scrape their sites for emails."""
    url = "https://www.ycombinator.com/companies"
    if query:
        url += f"?query={requests.utils.quote(query)}"
    html = _get(url)
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    company_urls: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/companies/") and href.count("/") == 2:
            company_urls.append(urljoin("https://www.ycombinator.com", href))
        if len(company_urls) >= limit:
            break

    leads: list[Lead] = []
    for c_url in company_urls[:limit]:
        page = _get(c_url) or ""
        site_match = re.search(r'href="(https?://[^"]+)"[^>]*>(?:Website|Visit)', page, re.I)
        if not site_match:
            # fall back: first external link that isn't social
            site_match = re.search(
                r'href="(https?://(?!(?:www\.)?(?:ycombinator|twitter|x\.com|linkedin|github|crunchbase|facebook)\.)[^"]+)"',
                page,
            )
        if not site_match:
            continue
        company_site = site_match.group(1)
        leads.extend(scrape_website_for_emails(company_site))
        time.sleep(0.5)  # be polite

    for lead in leads:
        lead.source = "yc"
    return leads


# --------------------------------------------------------------------------
# Source 3: Product Hunt recent launches
# --------------------------------------------------------------------------
def product_hunt_recent(limit: int = 25) -> list[Lead]:
    html = _get("https://www.producthunt.com/")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    product_links = set()
    for a in soup.find_all("a", href=True):
        if a["href"].startswith("/posts/"):
            product_links.add(urljoin("https://www.producthunt.com", a["href"]))
        if len(product_links) >= limit:
            break

    leads: list[Lead] = []
    for p_url in list(product_links)[:limit]:
        page = _get(p_url) or ""
        # Product Hunt "Visit" links point to the maker's site via tracking redirect.
        ext_match = re.search(r'href="(https?://(?!(?:www\.)?producthunt|twitter|x\.com|linkedin|facebook)[^"]+)"', page)
        if not ext_match:
            continue
        site = ext_match.group(1)
        leads.extend(scrape_website_for_emails(site))
        time.sleep(0.5)

    for lead in leads:
        lead.source = "producthunt"
    return leads


# --------------------------------------------------------------------------
# Source 4: Hunter.io domain search (optional, paid API)
# --------------------------------------------------------------------------
def hunter_domain_search(domain: str, api_key: str, limit: int = 10) -> list[Lead]:
    try:
        r = requests.get(
            "https://api.hunter.io/v2/domain-search",
            params={"domain": domain, "api_key": api_key, "limit": limit},
            timeout=20,
        )
        if r.status_code != 200:
            return []
        data = r.json().get("data", {})
    except requests.RequestException:
        return []

    company = data.get("organization") or domain.split(".")[0].title()
    leads = []
    for em in data.get("emails", []):
        if em.get("confidence", 0) < 50:
            continue
        leads.append(Lead(
            email=em["value"].lower(),
            company=company,
            domain=domain,
            first_name=em.get("first_name"),
            last_name=em.get("last_name"),
            role=em.get("position"),
            source="hunter",
        ))
    return leads


# --------------------------------------------------------------------------
# Source 5: Email pattern guessing (last resort)
# --------------------------------------------------------------------------
def guess_emails(domain: str, patterns: Iterable[str],
                 first: str | None = None, last: str | None = None) -> list[Lead]:
    leads = []
    for pat in patterns:
        # Skip patterns that need a name we don't have — otherwise we'd produce
        # malformed addresses like "@domain.com" or ".@domain.com".
        if "{first}" in pat and not first:
            continue
        if "{last}" in pat and not last:
            continue
        try:
            email = pat.format(domain=domain, first=(first or "").lower(),
                               last=(last or "").lower()).strip()
        except (KeyError, IndexError):
            continue
        if "@" not in email or "{" in email:
            continue
        local = email.split("@", 1)[0]
        if not local or local in (".", "_") or local.startswith("."):
            continue
        leads.append(Lead(email=email, domain=domain, source="guessed"))
    return leads


# --------------------------------------------------------------------------
# Orchestrator
# --------------------------------------------------------------------------
def find_leads(config: dict, query: str = "", limit_per_source: int = 25) -> list[dict]:
    """Run all enabled discovery sources, return a deduped list of lead dicts."""
    sources = config.get("discovery", {}).get("sources", {})
    all_leads: dict[str, Lead] = {}  # keyed by email

    def add(items: list[Lead]):
        for lead in items:
            if "@" not in lead.email:
                continue
            existing = all_leads.get(lead.email)
            if not existing:
                all_leads[lead.email] = lead
            else:
                # merge non-null fields, keep first source
                for k, v in lead.as_dict().items():
                    if not getattr(existing, k, None):
                        setattr(existing, k, v)

    if sources.get("yc_directory"):
        add(yc_directory(query=query, limit=limit_per_source))
    if sources.get("product_hunt"):
        add(product_hunt_recent(limit=limit_per_source))

    hunter_key = os.getenv("HUNTER_API_KEY")
    if sources.get("hunter_api") and hunter_key:
        # Hunter is per-domain. Re-run on domains we discovered above.
        discovered_domains = {l.domain for l in all_leads.values() if l.domain}
        for d in list(discovered_domains)[:limit_per_source]:
            add(hunter_domain_search(d, hunter_key))
            time.sleep(0.3)

    return [l.as_dict() for l in all_leads.values()]


# --------------------------------------------------------------------------
# Autonomous daily pipeline
# --------------------------------------------------------------------------
TARGETS_DIR = Path(__file__).resolve().parent.parent / "targets"


def _load_target_domains() -> list[str]:
    """Read every targets/*.txt file. One domain per line, # comments stripped."""
    if not TARGETS_DIR.exists():
        return []
    domains: list[str] = []
    seen: set[str] = set()
    for f in sorted(TARGETS_DIR.glob("*.txt")):
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            d = line.lower()
            if d not in seen:
                seen.add(d)
                domains.append(d)
    return domains


def _iter_targets_file(config: dict) -> Iterator[Lead]:
    """Scrape each domain in targets/*.txt for public emails."""
    for domain in _load_target_domains():
        try:
            leads = scrape_website_for_emails(domain)
        except Exception:
            leads = []
        for ld in leads:
            ld.source = "targets_file"
            yield ld
        time.sleep(0.3)


def _iter_yc(config: dict, query: str = "", limit: int = 50) -> Iterator[Lead]:
    for ld in yc_directory(query=query, limit=limit):
        yield ld


def _iter_product_hunt(config: dict, limit: int = 50) -> Iterator[Lead]:
    for ld in product_hunt_recent(limit=limit):
        yield ld


def _iter_domains(domains: Iterable[str], source_label: str) -> Iterator[Lead]:
    for domain in domains:
        try:
            leads = scrape_website_for_emails(domain)
        except Exception:
            leads = []
        for ld in leads:
            ld.source = source_label
            yield ld
        time.sleep(0.3)


def discover_until_for_service(service: dict, target: int, db, cfg: dict,
                               do_smtp_probe: bool = False,
                               on_added: Callable[[dict], None] | None = None,
                               max_gemini_batches: int = 4) -> dict:
    """Find `target` verified leads for one service.

    Strategy:
      1. Ask Gemini for ~target*3 candidate domains tailored to the service ICP.
      2. Scrape each domain for public emails. Verify each. Save tagged with
         service slug. Stop when quota met.
      3. If Gemini runs out and we're still short, fall back to targets/*.txt.
      4. If Gemini still has more to offer, request additional batches
         (avoiding domains we've already tried).
    """
    from . import client_finder

    slug = service.get("slug") or "default"
    added = 0
    seen_emails: set[str] = set()
    tried_domains: list[str] = []
    summary = {
        "service": slug, "added": 0, "skipped_seen": 0, "skipped_unverified": 0,
        "per_source": {}, "reasons": {}, "gemini_batches": 0,
    }

    def consume(it: Iterator[Lead], source_name: str) -> None:
        nonlocal added
        summary["per_source"].setdefault(source_name, 0)
        for ld in it:
            if added >= target:
                return
            email = (ld.email or "").lower().strip()
            if not email or email in seen_emails:
                summary["skipped_seen"] += 1
                continue
            seen_emails.add(email)
            existing = db.get_lead_by_email(email)
            if existing and existing.get("verified"):
                summary["skipped_seen"] += 1
                continue
            v = _verifier.verify(email, do_smtp_probe=do_smtp_probe)
            if not v["verified"]:
                summary["skipped_unverified"] += 1
                summary["reasons"][v["reason"]] = summary["reasons"].get(v["reason"], 0) + 1
                continue
            payload = ld.as_dict()
            payload["source"] = source_name
            payload["service"] = slug
            payload["verified"] = 1
            payload["verified_method"] = v["method"]
            payload["verified_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.upsert_lead(**payload)
            added += 1
            summary["per_source"][source_name] += 1
            if on_added:
                on_added(payload)

    # 1) Gemini-driven discovery in batches
    while added < target and summary["gemini_batches"] < max_gemini_batches:
        try:
            batch = client_finder.candidate_domains(
                service, n=max(80, (target - added) * 3),
                exclude=tried_domains,
            )
        except RuntimeError as exc:
            summary["gemini_error"] = str(exc)
            batch = []
        if not batch:
            break
        summary["gemini_batches"] += 1
        tried_domains.extend(batch)
        consume(_iter_domains(batch, "gemini"), "gemini")

    # 2) Fallback: targets/*.txt (generic seed list, not ICP-specific)
    if added < target:
        consume(_iter_targets_file(cfg), "targets_file")

    summary["added"] = added
    summary["tried_domains"] = len(tried_domains)
    return summary


def discover_until(target: int, db, cfg: dict, do_smtp_probe: bool = False,
                   on_added: Callable[[dict], None] | None = None) -> dict:
    """Legacy entrypoint: untagged discovery using only static sources.

    Use discover_until_for_service() for service-aware ICP-driven discovery.
    """
    sources: list[tuple[str, Iterator[Lead]]] = [
        ("targets_file", _iter_targets_file(cfg)),
        ("yc", _iter_yc(cfg, limit=80)),
        ("producthunt", _iter_product_hunt(cfg, limit=40)),
    ]

    added = 0
    seen: set[str] = set()
    summary = {
        "added": 0, "skipped_seen": 0, "skipped_unverified": 0,
        "per_source": {}, "reasons": {},
    }

    for source_name, it in sources:
        if added >= target:
            break
        summary["per_source"].setdefault(source_name, 0)
        for ld in it:
            if added >= target:
                break
            email = (ld.email or "").lower().strip()
            if not email or email in seen:
                summary["skipped_seen"] += 1
                continue
            seen.add(email)
            existing = db.get_lead_by_email(email)
            if existing and existing.get("verified"):
                summary["skipped_seen"] += 1
                continue
            v = _verifier.verify(email, do_smtp_probe=do_smtp_probe)
            if not v["verified"]:
                summary["skipped_unverified"] += 1
                summary["reasons"][v["reason"]] = summary["reasons"].get(v["reason"], 0) + 1
                continue
            payload = ld.as_dict()
            payload["source"] = source_name
            payload["verified"] = 1
            payload["verified_method"] = v["method"]
            payload["verified_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.upsert_lead(**payload)
            added += 1
            summary["per_source"][source_name] += 1
            if on_added:
                on_added(payload)

    summary["added"] = added
    return summary


def find_for_domain(domain: str, config: dict) -> list[dict]:
    """Find leads for one specific domain (used when user supplies a target)."""
    leads: dict[str, Lead] = {}
    company_hint: str | None = None

    if config.get("discovery", {}).get("sources", {}).get("website_scrape", True):
        scraped = scrape_website_for_emails(domain)
        for l in scraped:
            leads.setdefault(l.email, l)
            company_hint = company_hint or l.company

    hunter_key = os.getenv("HUNTER_API_KEY")
    if config.get("discovery", {}).get("sources", {}).get("hunter_api") and hunter_key:
        for l in hunter_domain_search(domain, hunter_key):
            leads.setdefault(l.email, l)
            company_hint = company_hint or l.company

    if not company_hint:
        home = _get("https://" + domain if not domain.startswith("http") else domain)
        if home:
            company_hint = _company_name_from_html(home)

    if not leads:
        # Last resort: pattern guesses (caller must verify deliverability separately)
        patterns = config.get("discovery", {}).get("email_patterns", [])
        for l in guess_emails(domain, patterns):
            l.company = company_hint
            leads.setdefault(l.email, l)

    return [l.as_dict() for l in leads.values()]
