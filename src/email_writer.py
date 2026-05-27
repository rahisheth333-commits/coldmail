"""Write personalized cold emails using Google Gemini.

Initial outreach and follow-ups go through the same writer. For follow-ups we
pass the prior thread so the model can vary tone and reference past messages
without sounding like a copy-paste.
"""
from __future__ import annotations

import json
import os
import re

import google.generativeai as genai

WRITE_MODEL = "gemini-2.5-flash"
CLASSIFY_MODEL = "gemini-2.0-flash"

BASE_RULES = """You are a senior B2B cold-email copywriter writing on behalf of a real independent operator.

Hard rules:
- Output STRICT JSON with exactly three keys: "subject", "body", and "portfolio_url_used". No prose outside the JSON.
- Subject: follow the sender's subject_style guidance precisely. No emojis. No ALL CAPS.
- Body: plain text only (no HTML, no markdown bullets). Use short paragraphs separated by blank lines.
- The opening line MUST reference something specific you know about the recipient's company. If research is thin, reference their domain or product name plausibly — never invent funding rounds, metrics, customers, or quotes.
- Be honest. Do not fabricate prior contact, mutual connections, or shared meetings.
- Match the requested tone exactly. Default to founder-to-founder, conversational, direct.
- End with one low-friction ask (a yes/no question or a single-click reply). No multi-step CTAs.
- Word limit on the body is a hard ceiling — count words and stay under it.
- Do not use the words: "I hope this email finds you well", "synergy", "circle back", "leverage", "revolutionary", "game-changer", "ecosystem".
- Sign off with the sender's first name only on its own line."""

PORTFOLIO_RULE_WITH = """
Portfolio rule (CRITICAL):
- The sender has a list of portfolios. Each entry has: title, description, url, and optionally tags, client_type, outcome.
- Pick EXACTLY ONE portfolio that best matches this recipient. Match priority: (1) tags overlap with the recipient's vertical/stage, (2) client_type similarity, (3) description fit. Outcome can be referenced for credibility.
- Include that portfolio's URL inline in the body as a short natural reference (e.g. "here's a similar one I built: <url>"). Do not list multiple portfolios. Do not paste the description verbatim.
- Set "portfolio_url_used" in the JSON to the exact URL you referenced."""

PORTFOLIO_RULE_WITHOUT = """
Portfolio rule:
- No portfolios are configured. Do not invent or include any URL. Set "portfolio_url_used" to "" (empty string)."""


def _build_system_prompt(sender: dict, has_portfolios: bool) -> str:
    role = (sender.get("role") or "independent operator").strip()
    persona = f"\n\nThe sender's role is: {role}. Write from that perspective."
    portfolio_block = PORTFOLIO_RULE_WITH if has_portfolios else PORTFOLIO_RULE_WITHOUT
    return BASE_RULES + persona + portfolio_block


def _configure() -> None:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set. Add it to .env")
    genai.configure(api_key=key)


def _extract_json(text: str) -> dict:
    """Gemini usually returns clean JSON, but accept fenced or trailing-text variants."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        brace = re.search(r"\{.*\}", text, re.DOTALL)
        if brace:
            text = brace.group(0)
    return json.loads(text)


def _render_user_prompt(lead: dict, research: dict, cfg: dict, kind: str,
                        prior_thread: list[dict] | None = None) -> str:
    sender = cfg["sender"]
    service = cfg["service"]
    email_cfg = cfg["email"]

    portfolios = sender.get("portfolios") or []

    parts = [
        f"Write a {kind} cold email.",
        "",
        "=== SENDER ===",
        json.dumps({k: v for k, v in sender.items() if k != "portfolios"}, indent=2),
        "",
    ]
    if portfolios:
        parts += [
            "=== PORTFOLIOS (pick exactly one whose description best matches this recipient) ===",
            json.dumps(portfolios, indent=2),
            "",
        ]
    parts += [
        "=== SERVICE OFFERING ===",
        json.dumps(service, indent=2),
        "",
        "=== RECIPIENT ===",
        json.dumps({
            "email": lead.get("email"),
            "company": lead.get("company"),
            "first_name": lead.get("first_name"),
            "last_name": lead.get("last_name"),
            "role": lead.get("role"),
            "domain": lead.get("domain"),
        }, indent=2),
        "",
        "=== RESEARCH ON THEIR COMPANY ===",
        json.dumps(research or {"fetched": False}, indent=2)[:3000],
        "",
        "=== STYLE ===",
        f"subject_style: {email_cfg.get('subject_style', '')}",
        f"tone: {email_cfg.get('tone', '')}",
    ]

    if prior_thread:
        parts += [
            "",
            "=== PRIOR THREAD (oldest first) ===",
            json.dumps(prior_thread, indent=2)[:3000],
            "",
            "This is follow-up #" + str(sum(1 for m in prior_thread if m["direction"] == "out")),
            "Vary the angle from the previous emails. Acknowledge the silence briefly without guilt-tripping. "
            "Offer a different hook or a smaller ask. Do not repeat the subject line.",
        ]

    parts += [
        "",
        "Return JSON: {\"subject\": \"...\", \"body\": \"...\", \"portfolio_url_used\": \"...\"}",
    ]
    return "\n".join(parts)


def write_email(lead: dict, research: dict, cfg: dict, *,
                kind: str = "initial",
                prior_thread: list[dict] | None = None) -> dict:
    """Generate {subject, body} for the next outbound email to this lead."""
    _configure()
    user_prompt = _render_user_prompt(lead, research, cfg, kind, prior_thread)
    sender = cfg.get("sender", {}) or {}
    system_prompt = _build_system_prompt(sender, bool(sender.get("portfolios")))

    model = genai.GenerativeModel(
        WRITE_MODEL,
        system_instruction=system_prompt,
        generation_config={
            "max_output_tokens": 1024,
            "response_mime_type": "application/json",
        },
    )
    resp = model.generate_content(user_prompt)
    raw = resp.text or ""
    data = _extract_json(raw)
    if "subject" not in data or "body" not in data:
        raise ValueError(f"Email writer returned bad JSON: {raw[:200]}")
    return {"subject": data["subject"].strip(), "body": data["body"].strip()}


CLASSIFY_SYSTEM = """You classify cold-email replies. Output STRICT JSON:
{"intent": "yes" | "no" | "unsubscribe" | "later" | "auto" | "other", "confidence": 0.0-1.0, "summary": "..."}

Definitions:
- yes: positive interest, wants to chat / meet / learn more / pricing
- no: explicit decline, not interested, not a fit
- unsubscribe: asks to be removed, stop emailing, opt out
- later: not now but maybe later, in N months, after fundraise, etc.
- auto: out-of-office, vacation responder, bounce notification, autoreply
- other: ambiguous or unrelated"""


def classify_reply(body: str) -> dict:
    """Decide what the recipient's reply means."""
    _configure()
    model = genai.GenerativeModel(
        CLASSIFY_MODEL,
        system_instruction=CLASSIFY_SYSTEM,
        generation_config={
            "max_output_tokens": 200,
            "response_mime_type": "application/json",
        },
    )
    resp = model.generate_content(f"Reply text:\n\n{body[:3000]}")
    raw = resp.text or ""
    try:
        return _extract_json(raw)
    except (json.JSONDecodeError, ValueError):
        return {"intent": "other", "confidence": 0.0, "summary": "parse failed"}
