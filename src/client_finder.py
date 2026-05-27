"""Generate candidate client domains for a service using Gemini.

Given a service definition (pitch + ICP keywords/traits), ask Gemini to
list real company domains that would be a fit. Domains are then handed
to the existing scrape + verify pipeline in lead_finder.
"""
from __future__ import annotations

import json
import os
import re
import time

import google.generativeai as genai

MODEL = "gemini-2.5-flash"

DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9\-.]*\.[a-z]{2,}$")

SYSTEM = """You are a B2B prospecting assistant. Given a service description and an ideal
customer profile (ICP), return a JSON list of REAL company web domains that match the ICP.

Rules:
- Return STRICT JSON: {"domains": ["example.com", "acme.co", ...]}
- Bare apex domains only — no http://, no www., no paths.
- All-lowercase. No duplicates.
- Each company must be a real, existing business — not a placeholder.
- Skip mega-corps (Apple, Google, Microsoft, etc.) — focus on the target ICP exactly.
- Prefer recently-funded / early-stage companies when the ICP says "early-stage" or "pre-seed".
- Spread across sub-industries inside the requested keywords; do not return 100 copies of the same niche.
"""


def _configure() -> None:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError(
            "GEMINI_API_KEY not set. Add it to .env to enable Gemini-based client discovery."
        )
    genai.configure(api_key=key)


def _extract_json(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        brace = re.search(r"\{.*\}", text, re.DOTALL)
        if brace:
            text = brace.group(0)
    return json.loads(text)


def _build_prompt(service: dict, n: int, exclude: list[str]) -> str:
    parts = [
        "=== SERVICE BEING SOLD ===",
        json.dumps({
            "name": service.get("name"),
            "pitch": service.get("pitch"),
        }, indent=2),
        "",
        "=== IDEAL CUSTOMER PROFILE ===",
        json.dumps({
            "keywords": service.get("target_keywords") or [],
            "company_traits": service.get("target_company_traits") or [],
            "buyer_roles": service.get("target_roles") or [],
        }, indent=2),
        "",
        f"Return exactly {n} real company domains that match this ICP.",
    ]
    if exclude:
        parts += [
            "",
            "Do NOT include any of these (already used):",
            json.dumps(exclude[:200]),
        ]
    parts += [
        "",
        'Format: {"domains": ["..."]}',
    ]
    return "\n".join(parts)


def candidate_domains(service: dict, n: int = 150,
                      exclude: list[str] | None = None,
                      max_retries: int = 2) -> list[str]:
    """Return up to N candidate domains for this service. Empty list on failure."""
    _configure()
    model = genai.GenerativeModel(
        MODEL,
        system_instruction=SYSTEM,
        generation_config={
            "max_output_tokens": 4096,
            "response_mime_type": "application/json",
            "temperature": 0.9,
        },
    )
    prompt = _build_prompt(service, n, exclude or [])

    for attempt in range(max_retries + 1):
        try:
            resp = model.generate_content(prompt)
            data = _extract_json(resp.text or "")
            raw = data.get("domains") or []
            cleaned: list[str] = []
            seen: set[str] = set()
            ex = {d.lower() for d in (exclude or [])}
            for item in raw:
                d = str(item).strip().lower()
                d = d.replace("https://", "").replace("http://", "").rstrip("/")
                if d.startswith("www."):
                    d = d[4:]
                d = d.split("/", 1)[0]
                if not DOMAIN_RE.match(d):
                    continue
                if d in seen or d in ex:
                    continue
                seen.add(d)
                cleaned.append(d)
            if cleaned:
                return cleaned
        except (json.JSONDecodeError, ValueError, RuntimeError):
            if attempt == max_retries:
                return []
            time.sleep(1.5)
    return []
