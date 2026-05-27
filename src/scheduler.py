"""Orchestrate the send / check-reply / follow-up loop.

Status state machine for a lead:
    new -> researched -> contacted -> (replied_yes | replied_no | replied_other
                                       | exhausted | bounced)

The scheduler:
- Picks new leads, researches and sends initial emails (up to daily cap).
- Checks contacted leads for replies; if a reply arrived, classifies it and
  moves the lead to its terminal status.
- For contacted leads with no reply whose next_action_at has passed, sends a
  follow-up — unless we've hit max_followups (then status -> exhausted).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import email_writer, researcher
from .db import DB, now
from .gmail_client import GmailClient


def _iso_in(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Send initial emails to all `new` leads (up to daily cap).
# ---------------------------------------------------------------------------
def send_initial_batch(db: DB, gmail: GmailClient, cfg: dict, dry_run: bool = False) -> dict:
    daily_cap = cfg["email"]["daily_send_limit"]
    interval = cfg["email"]["followup_interval_days"]
    sent_today = db.sent_today_count()
    remaining = max(0, daily_cap - sent_today)
    if remaining == 0:
        return {"sent": 0, "skipped": "daily cap reached"}

    leads = db.leads_due("new")
    sent = 0
    errors: list[dict] = []
    for lead in leads:
        if sent >= remaining:
            break
        try:
            # Research (cached if already done)
            if not lead.get("research_json"):
                website = lead.get("domain") or ""
                research = researcher.research_company(website) if website else {}
                db.update_lead(lead["id"], research_json=researcher.serialize(research))
                lead["research_json"] = researcher.serialize(research)
            research = researcher.deserialize(lead.get("research_json"))

            email = email_writer.write_email(lead, research, cfg, kind="initial")

            if dry_run:
                print(f"[DRY] -> {lead['email']}\n  {email['subject']}\n  {email['body'][:200]}...\n")
                sent += 1
                continue

            result = gmail.send(
                to=lead["email"],
                subject=email["subject"],
                body=email["body"] + f"\n\n--\n{cfg['sender']['name']}",
                from_name=cfg["sender"]["name"],
            )
            db.record_email(lead["id"], "out", "initial", email["subject"], email["body"],
                            result["messageId"], result["threadId"])
            db.update_lead(
                lead["id"],
                status="contacted",
                thread_id=result["threadId"],
                message_id=result["messageId"],
                last_action_at=now(),
                next_action_at=_iso_in(interval),
            )
            sent += 1
        except Exception as e:
            errors.append({"lead_id": lead["id"], "email": lead["email"], "error": str(e)})

    return {"sent": sent, "errors": errors}


# ---------------------------------------------------------------------------
# Check replies on contacted leads and route based on intent.
# ---------------------------------------------------------------------------
def process_replies(db: DB, gmail: GmailClient) -> dict:
    contacted = db.leads_by_status("contacted")
    handled = {"yes": 0, "no": 0, "later": 0, "unsubscribe": 0, "auto": 0, "other": 0}
    for lead in contacted:
        if not lead.get("thread_id"):
            continue
        replies = gmail.fetch_thread_replies(lead["thread_id"])
        if not replies:
            continue

        # We only care about the latest reply we haven't recorded.
        history = db.thread_history(lead["id"])
        seen_ids = {h["message_id"] for h in history if h["message_id"]}
        new_replies = [r for r in replies if r.get("messageId") not in seen_ids]
        if not new_replies:
            continue

        latest = new_replies[-1]
        db.record_email(lead["id"], "in", "reply", latest.get("subject", ""),
                        latest.get("body", "") or latest.get("snippet", ""),
                        latest.get("messageId"), lead["thread_id"])

        classification = email_writer.classify_reply(latest.get("body") or latest.get("snippet", ""))
        intent = classification.get("intent", "other")
        handled[intent] = handled.get(intent, 0) + 1

        status_map = {
            "yes": "replied_yes",
            "no": "replied_no",
            "unsubscribe": "replied_no",  # stop sending either way
            "later": "replied_other",
            "auto": "contacted",          # ignore autoresponders, keep cadence
            "other": "replied_other",
        }
        new_status = status_map.get(intent, "replied_other")
        update: dict = {"status": new_status, "last_action_at": now()}
        if new_status == "contacted":
            # autoresponder — push next follow-up out a little
            update["next_action_at"] = _iso_in(1)
        else:
            update["next_action_at"] = None
        db.update_lead(lead["id"], **update)

    return handled


# ---------------------------------------------------------------------------
# Send follow-ups to contacted leads whose next_action_at is due.
# ---------------------------------------------------------------------------
def send_followups(db: DB, gmail: GmailClient, cfg: dict, dry_run: bool = False) -> dict:
    daily_cap = cfg["email"]["daily_send_limit"]
    max_followups = cfg["email"]["max_followups"]
    interval = cfg["email"]["followup_interval_days"]
    remaining = max(0, daily_cap - db.sent_today_count())
    if remaining == 0:
        return {"sent": 0, "skipped": "daily cap reached"}

    due = db.leads_due("contacted")
    sent = 0
    errors: list[dict] = []
    for lead in due:
        if sent >= remaining:
            break
        if lead["followup_count"] >= max_followups:
            db.update_lead(lead["id"], status="exhausted", next_action_at=None,
                           last_action_at=now())
            continue

        try:
            research = researcher.deserialize(lead.get("research_json"))
            prior = [
                {"direction": m["direction"], "subject": m["subject"], "body": m["body"][:500]}
                for m in db.thread_history(lead["id"])
            ]
            email = email_writer.write_email(lead, research, cfg, kind="followup",
                                             prior_thread=prior)

            if dry_run:
                print(f"[DRY-FOLLOWUP] -> {lead['email']}\n  {email['subject']}\n  {email['body'][:200]}...\n")
                sent += 1
                continue

            result = gmail.send(
                to=lead["email"],
                subject=email["subject"],
                body=email["body"] + f"\n\n--\n{cfg['sender']['name']}",
                in_reply_to=lead.get("message_id"),
                thread_id=lead.get("thread_id"),
                from_name=cfg["sender"]["name"],
            )
            db.record_email(lead["id"], "out", "followup", email["subject"], email["body"],
                            result["messageId"], result["threadId"])
            db.update_lead(
                lead["id"],
                followup_count=lead["followup_count"] + 1,
                last_action_at=now(),
                next_action_at=_iso_in(interval),
                message_id=result["messageId"],
            )
            sent += 1
        except Exception as e:
            errors.append({"lead_id": lead["id"], "email": lead["email"], "error": str(e)})

    return {"sent": sent, "errors": errors}
