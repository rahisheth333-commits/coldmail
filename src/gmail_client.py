"""Gmail SMTP + IMAP client using an App Password.

Sends mail via SMTP and reads replies via IMAP, using Gmail's X-GM-THRID
extension to track threads so the rest of the codebase (which stores a
`thread_id` per lead) keeps working unchanged.

Setup:
  1. Enable 2-Step Verification on your Google account.
  2. Generate an app password at https://myaccount.google.com/apppasswords
  3. Enable IMAP in Gmail settings (Settings -> Forwarding and POP/IMAP).
  4. Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env.
"""
from __future__ import annotations

import email
import email.message
import email.utils
import imaplib
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

ALL_MAIL = '"[Gmail]/All Mail"'
SENT_MAIL = '"[Gmail]/Sent Mail"'


def _creds() -> tuple[str, str]:
    addr = os.environ.get("GMAIL_ADDRESS")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not addr or not pw:
        raise RuntimeError(
            "GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be set in .env. "
            "Generate an app password at https://myaccount.google.com/apppasswords"
        )
    return addr, pw


class GmailClient:
    def __init__(self):
        self.address, self._password = _creds()

    # ------------------------------------------------------------------
    def send(self, to: str, subject: str, body: str,
             in_reply_to: str | None = None, thread_id: str | None = None,
             from_name: str | None = None) -> dict:
        msg = EmailMessage()
        msg["To"] = to
        msg["From"] = f"{from_name} <{self.address}>" if from_name else self.address
        msg["Subject"] = subject
        message_id = email.utils.make_msgid(domain=self.address.split("@", 1)[1])
        msg["Message-ID"] = message_id
        msg["Date"] = email.utils.formatdate(localtime=True)
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(body)

        context = ssl.create_default_context()
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context) as smtp:
                smtp.login(self.address, self._password)
                smtp.send_message(msg)
        except smtplib.SMTPException as e:
            raise RuntimeError(f"SMTP send failed: {e}") from e

        gmail_thread_id = self._lookup_thread_id(message_id) or thread_id
        return {
            "id": message_id,
            "threadId": gmail_thread_id,
            "messageId": message_id,
        }

    # ------------------------------------------------------------------
    def fetch_thread_replies(self, thread_id: str, exclude_self: bool = True) -> list[dict]:
        if not thread_id:
            return []
        imap = self._open_imap()
        try:
            imap.select(ALL_MAIL, readonly=True)
            typ, data = imap.uid("SEARCH", None, f"X-GM-THRID {thread_id}")
            if typ != "OK" or not data or not data[0]:
                return []
            uids = data[0].split()
            out: list[dict] = []
            for uid in uids:
                typ, fetched = imap.uid("FETCH", uid, "(RFC822)")
                if typ != "OK" or not fetched or not fetched[0]:
                    continue
                raw = fetched[0][1]
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                msg = email.message_from_bytes(raw)
                from_addr = msg.get("From", "")
                if exclude_self and self.address.lower() in from_addr.lower():
                    continue
                body_text = _extract_plaintext(msg)
                out.append({
                    "id": msg.get("Message-ID"),
                    "threadId": thread_id,
                    "from": from_addr,
                    "subject": msg.get("Subject", ""),
                    "messageId": msg.get("Message-ID"),
                    "internalDate": msg.get("Date"),
                    "snippet": body_text[:200],
                    "body": body_text,
                })
            return out
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    def has_reply(self, thread_id: str) -> bool:
        return bool(self.fetch_thread_replies(thread_id, exclude_self=True))

    # ------------------------------------------------------------------
    def _open_imap(self) -> imaplib.IMAP4_SSL:
        try:
            imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
            imap.login(self.address, self._password)
            return imap
        except imaplib.IMAP4.error as e:
            raise RuntimeError(
                f"IMAP login failed ({e}). Check GMAIL_APP_PASSWORD and that "
                "IMAP is enabled in Gmail settings."
            ) from e

    def _lookup_thread_id(self, message_id: str) -> str | None:
        """Find the Gmail thread id (X-GM-THRID) for a message we just sent.

        Gmail can take a moment to index the message after SMTP delivery, so we
        poll briefly. Returns None if not found.
        """
        for _ in range(6):
            try:
                imap = self._open_imap()
                try:
                    imap.select(SENT_MAIL, readonly=True)
                    typ, data = imap.uid(
                        "SEARCH", None, "HEADER", "Message-ID", message_id
                    )
                    if typ == "OK" and data and data[0]:
                        uid = data[0].split()[-1]
                        typ, fetched = imap.uid("FETCH", uid, "(X-GM-THRID)")
                        if typ == "OK" and fetched and fetched[0]:
                            line = fetched[0]
                            if isinstance(line, (bytes, bytearray)):
                                line = line.decode(errors="replace")
                            m = re.search(r"X-GM-THRID (\d+)", str(line))
                            if m:
                                return m.group(1)
                finally:
                    try:
                        imap.logout()
                    except Exception:
                        pass
            except imaplib.IMAP4.error:
                pass
            time.sleep(1)
        return None


def _extract_plaintext(msg: email.message.Message) -> str:
    """Pull plaintext from an email.message — fall back to HTML stripped."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(
                        part.get_content_charset() or "utf-8", errors="replace"
                    )
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                from bs4 import BeautifulSoup
                html = payload.decode(
                    part.get_content_charset() or "utf-8", errors="replace"
                )
                return BeautifulSoup(html, "lxml").get_text(" ", strip=True)
        return ""

    payload = msg.get_payload(decode=True)
    if not payload:
        return ""
    text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    if msg.get_content_type() == "text/html":
        from bs4 import BeautifulSoup
        return BeautifulSoup(text, "lxml").get_text(" ", strip=True)
    return text
