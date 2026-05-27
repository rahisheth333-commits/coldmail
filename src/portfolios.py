"""Manage portfolio entries that the email writer pulls from.

Portfolios live in ./portfolios.yaml at the project root so they can be added
or removed via CLI without touching config.yaml.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

PORTFOLIOS_PATH = Path(__file__).resolve().parent.parent / "portfolios.yaml"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:50] or "portfolio"


def load() -> list[dict[str, Any]]:
    if not PORTFOLIOS_PATH.exists():
        return []
    data = yaml.safe_load(PORTFOLIOS_PATH.read_text()) or {}
    return list(data.get("portfolios") or [])


def save(portfolios: list[dict[str, Any]]) -> None:
    PORTFOLIOS_PATH.write_text(
        yaml.safe_dump({"portfolios": portfolios}, sort_keys=False, allow_unicode=True)
    )


def find(slug: str) -> dict[str, Any] | None:
    for p in load():
        if p.get("slug") == slug:
            return p
    return None


def add(*, title: str, description: str, url: str,
        tags: list[str] | None = None,
        client_type: str | None = None,
        outcome: str | None = None,
        slug: str | None = None) -> dict[str, Any]:
    portfolios = load()
    base = (slug or _slugify(title)).strip()
    final_slug = base
    existing = {p.get("slug") for p in portfolios}
    n = 2
    while final_slug in existing:
        final_slug = f"{base}-{n}"
        n += 1

    entry: dict[str, Any] = {
        "slug": final_slug,
        "title": title.strip(),
        "description": description.strip(),
        "url": url.strip(),
    }
    if tags:
        entry["tags"] = tags
    if client_type:
        entry["client_type"] = client_type.strip()
    if outcome:
        entry["outcome"] = outcome.strip()

    portfolios.append(entry)
    save(portfolios)
    return entry


def remove(slug: str) -> bool:
    portfolios = load()
    kept = [p for p in portfolios if p.get("slug") != slug]
    if len(kept) == len(portfolios):
        return False
    save(kept)
    return True
