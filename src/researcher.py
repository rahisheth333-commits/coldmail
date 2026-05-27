"""Light-touch research on a startup before writing email copy.

Pulls homepage + about/team page text and returns a compact JSON blob the
email writer can ground itself in. We deliberately keep the payload small
because it gets fed to Claude on every send.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (compatible; ColdMailBot/1.0)"
HEADERS = {"User-Agent": UA}


def _fetch(url: str) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        return r.text if r.status_code == 200 else None
    except requests.RequestException:
        return None


def _visible_text(html: str, max_chars: int = 4000) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    text = " ".join(soup.get_text(" ").split())
    return text[:max_chars]


def _find_subpages(home_html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(home_html, "lxml")
    keywords = ("about", "team", "company", "product", "why", "mission")
    urls = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href_lower = a["href"].lower()
        if any(k in href_lower for k in keywords):
            full = urljoin(base_url, a["href"])
            if full not in seen and full.startswith("http"):
                seen.add(full)
                urls.append(full)
        if len(urls) >= 3:
            break
    return urls


def research_company(website: str) -> dict:
    """Return a small dict describing the company. Safe to call on a bare domain."""
    if not website.startswith("http"):
        website = "https://" + website
    home = _fetch(website)
    if not home:
        return {"website": website, "fetched": False}

    soup = BeautifulSoup(home, "lxml")
    title = (soup.title.string.strip() if soup.title and soup.title.string else "")
    desc_tag = soup.find("meta", attrs={"name": "description"}) or \
               soup.find("meta", property="og:description")
    description = desc_tag["content"].strip() if desc_tag and desc_tag.get("content") else ""

    h1 = soup.find("h1")
    headline = h1.get_text(" ", strip=True) if h1 else ""

    body_chunks = [_visible_text(home, max_chars=2000)]
    for sub_url in _find_subpages(home, website):
        sub_html = _fetch(sub_url)
        if sub_html:
            body_chunks.append(_visible_text(sub_html, max_chars=1500))

    return {
        "website": website,
        "fetched": True,
        "title": _clean(title),
        "headline": _clean(headline),
        "description": _clean(description),
        "snippets": [_clean(c) for c in body_chunks if c],
    }


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def serialize(research: dict) -> str:
    return json.dumps(research, ensure_ascii=False)


def deserialize(blob: str | None) -> dict:
    if not blob:
        return {}
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        return {}
