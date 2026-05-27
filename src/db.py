"""SQLite state store. Tracks leads, sent emails, replies, and status."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL UNIQUE,
    company         TEXT,
    domain          TEXT,
    first_name      TEXT,
    last_name       TEXT,
    role            TEXT,
    source          TEXT,
    research_json   TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
    -- new | researched | contacted | replied_yes | replied_no | replied_other | bounced | exhausted
    last_action_at  TEXT,
    next_action_at  TEXT,
    followup_count  INTEGER NOT NULL DEFAULT 0,
    thread_id       TEXT,
    message_id      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_next_action ON leads(next_action_at);

CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id     INTEGER NOT NULL,
    direction   TEXT NOT NULL,         -- 'out' or 'in'
    kind        TEXT,                  -- 'initial' | 'followup' | 'reply'
    subject     TEXT,
    body        TEXT,
    message_id  TEXT,
    thread_id   TEXT,
    sent_at     TEXT NOT NULL,
    FOREIGN KEY (lead_id) REFERENCES leads(id)
);

CREATE INDEX IF NOT EXISTS idx_emails_lead ON emails(lead_id);
CREATE INDEX IF NOT EXISTS idx_emails_thread ON emails(thread_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    def _migrate(self, c: sqlite3.Connection) -> None:
        """Idempotent ALTERs for columns added after the initial schema."""
        cols = {r["name"] for r in c.execute("PRAGMA table_info(leads)").fetchall()}
        if "verified" not in cols:
            c.execute("ALTER TABLE leads ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
        if "verified_method" not in cols:
            c.execute("ALTER TABLE leads ADD COLUMN verified_method TEXT")
        if "verified_at" not in cols:
            c.execute("ALTER TABLE leads ADD COLUMN verified_at TEXT")
        if "service" not in cols:
            c.execute("ALTER TABLE leads ADD COLUMN service TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_leads_service ON leads(service)")

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ---- leads ----
    def upsert_lead(self, **fields: Any) -> int:
        """Insert a lead by email, or update existing fields. Returns lead id."""
        email = fields["email"].strip().lower()
        fields["email"] = email
        ts = now()
        with self.conn() as c:
            row = c.execute("SELECT id FROM leads WHERE email = ?", (email,)).fetchone()
            if row:
                lead_id = row["id"]
                updates = {k: v for k, v in fields.items() if k != "email" and v is not None}
                if updates:
                    updates["updated_at"] = ts
                    cols = ", ".join(f"{k} = ?" for k in updates)
                    c.execute(f"UPDATE leads SET {cols} WHERE id = ?", (*updates.values(), lead_id))
                return lead_id
            fields.setdefault("status", "new")
            fields["created_at"] = ts
            fields["updated_at"] = ts
            cols = ", ".join(fields.keys())
            placeholders = ", ".join("?" * len(fields))
            cur = c.execute(f"INSERT INTO leads ({cols}) VALUES ({placeholders})", tuple(fields.values()))
            return cur.lastrowid

    def get_lead(self, lead_id: int) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            return dict(row) if row else None

    def get_lead_by_email(self, email: str) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM leads WHERE email = ?", (email.lower(),)).fetchone()
            return dict(row) if row else None

    def get_lead_by_thread(self, thread_id: str) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM leads WHERE thread_id = ?", (thread_id,)).fetchone()
            return dict(row) if row else None

    def leads_due(self, status: str, now_iso: str | None = None) -> list[dict]:
        """Leads whose next_action_at is <= now and currently in the given status."""
        now_iso = now_iso or now()
        with self.conn() as c:
            rows = c.execute(
                "SELECT * FROM leads WHERE status = ? AND (next_action_at IS NULL OR next_action_at <= ?)",
                (status, now_iso),
            ).fetchall()
            return [dict(r) for r in rows]

    def leads_by_status(self, status: str) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM leads WHERE status = ?", (status,)).fetchall()
            return [dict(r) for r in rows]

    def update_lead(self, lead_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.conn() as c:
            c.execute(f"UPDATE leads SET {cols} WHERE id = ?", (*fields.values(), lead_id))

    # ---- emails ----
    def record_email(self, lead_id: int, direction: str, kind: str, subject: str, body: str,
                     message_id: str | None, thread_id: str | None) -> int:
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO emails (lead_id, direction, kind, subject, body, message_id, thread_id, sent_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (lead_id, direction, kind, subject, body, message_id, thread_id, now()),
            )
            return cur.lastrowid

    def thread_history(self, lead_id: int) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                "SELECT * FROM emails WHERE lead_id = ? ORDER BY sent_at ASC", (lead_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- stats ----
    def stats(self) -> dict[str, int]:
        with self.conn() as c:
            rows = c.execute("SELECT status, COUNT(*) AS n FROM leads GROUP BY status").fetchall()
            return {r["status"]: r["n"] for r in rows}

    def verified_added_today_count(self, service: str | None = None) -> int:
        """How many verified leads were added today (UTC). Optionally per-service."""
        today = now()[:10]
        with self.conn() as c:
            if service is None:
                row = c.execute(
                    "SELECT COUNT(*) AS n FROM leads "
                    "WHERE verified = 1 AND substr(created_at, 1, 10) = ?",
                    (today,),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT COUNT(*) AS n FROM leads "
                    "WHERE verified = 1 AND service = ? AND substr(created_at, 1, 10) = ?",
                    (service, today),
                ).fetchone()
            return row["n"]

    def verified_added_today(self, service: str | None = None) -> list[dict]:
        """All verified leads created today (UTC). Optionally per-service."""
        today = now()[:10]
        with self.conn() as c:
            if service is None:
                rows = c.execute(
                    "SELECT * FROM leads "
                    "WHERE verified = 1 AND substr(created_at, 1, 10) = ? "
                    "ORDER BY created_at ASC",
                    (today,),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM leads "
                    "WHERE verified = 1 AND service = ? AND substr(created_at, 1, 10) = ? "
                    "ORDER BY created_at ASC",
                    (service, today),
                ).fetchall()
            return [dict(r) for r in rows]

    def sent_today_count(self) -> int:
        today = now()[:10]
        with self.conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM emails WHERE direction = 'out' AND substr(sent_at, 1, 10) = ?",
                (today,),
            ).fetchone()
            return row["n"]
