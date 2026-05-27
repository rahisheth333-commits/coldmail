"""Manage service definitions. Mirrors the portfolios module pattern.

Each service describes ONE offering Rahi sells and the ICP that buys it.
The discovery pipeline loops over enabled services and finds 100 verified
client emails per service per day.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

SERVICES_PATH = Path(__file__).resolve().parent.parent / "services.yaml"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:50] or "service"


def load() -> list[dict[str, Any]]:
    if not SERVICES_PATH.exists():
        return []
    data = yaml.safe_load(SERVICES_PATH.read_text()) or {}
    return list(data.get("services") or [])


def save(services: list[dict[str, Any]]) -> None:
    SERVICES_PATH.write_text(
        yaml.safe_dump({"services": services}, sort_keys=False, allow_unicode=True)
    )


def find(slug: str) -> dict[str, Any] | None:
    for s in load():
        if s.get("slug") == slug:
            return s
    return None


def enabled() -> list[dict[str, Any]]:
    return [s for s in load() if s.get("enabled", True)]


def add(*, name: str, pitch: str,
        target_keywords: list[str] | None = None,
        target_company_traits: list[str] | None = None,
        target_roles: list[str] | None = None,
        daily_email_target: int = 100,
        slug: str | None = None,
        enabled: bool = True) -> dict[str, Any]:
    services = load()
    base = (slug or _slugify(name)).strip()
    final_slug = base
    existing = {s.get("slug") for s in services}
    n = 2
    while final_slug in existing:
        final_slug = f"{base}-{n}"
        n += 1

    entry: dict[str, Any] = {
        "slug": final_slug,
        "name": name.strip(),
        "pitch": pitch.strip(),
        "target_keywords": target_keywords or [],
        "target_company_traits": target_company_traits or [],
        "target_roles": target_roles or [],
        "daily_email_target": int(daily_email_target),
        "enabled": bool(enabled),
    }
    services.append(entry)
    save(services)
    return entry


def remove(slug: str) -> bool:
    services = load()
    kept = [s for s in services if s.get("slug") != slug]
    if len(kept) == len(services):
        return False
    save(kept)
    return True


def set_enabled(slug: str, value: bool) -> bool:
    services = load()
    for s in services:
        if s.get("slug") == slug:
            s["enabled"] = bool(value)
            save(services)
            return True
    return False
