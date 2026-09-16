"""
Jarvis — email tools (IMAP read / SMTP send).

Deliberately kept separate from server.py / jarvis.py for now: this proves
the email connection works on its own, with no AI involved, before we let
Jarvis decide when to call it.

Env vars required:
  EMAIL_ADDRESS        your full email address
  EMAIL_APP_PASSWORD   the app password (NOT your normal login password)

Optional (only needed if the defaults below don't match your account type):
  EMAIL_IMAP_HOST   default: outlook.office365.com
  EMAIL_IMAP_PORT   default: 993
  EMAIL_SMTP_HOST   default: smtp.office365.com
  EMAIL_SMTP_PORT   default: 587

Note: personal @outlook.com/@hotmail.com/@live.com accounts sometimes need
  EMAIL_IMAP_HOST=imap-mail.outlook.com
  EMAIL_SMTP_HOST=smtp-mail.outlook.com
instead of the office365.com ones. If the office365.com defaults fail with
a connection/host error (not an auth error), try these instead.
"""

import imaplib
import re
import smtplib
import email
import os
from email.message import EmailMessage
from email.header import decode_header

IMAP_HOST = os.environ.get("EMAIL_IMAP_HOST", "outlook.office365.com")
IMAP_PORT = int(os.environ.get("EMAIL_IMAP_PORT", "993"))
SMTP_HOST = os.environ.get("EMAIL_SMTP_HOST", "smtp.office365.com")
SMTP_PORT = int(os.environ.get("EMAIL_SMTP_PORT", "587"))

MAX_BODY_CHARS = 3000  # keep individual email bodies from blowing up context


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is not set. export {name}=...")
    return value


def _decode(value):
    if value is None:
        return ""
    parts = decode_header(value)
    decoded = ""
    for text, enc in parts:
        if isinstance(text, bytes):
            decoded += text.decode(enc or "utf-8", errors="replace")
        else:
            decoded += text
    return decoded


def _strip_html(html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def _extract_body(msg: "email.message.Message") -> str:
    """Prefer plain text; fall back to a crude HTML strip if that's all there is."""
    plain, html = None, None

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp:
                continue
            if ctype == "text/plain" and plain is None:
                try:
                    plain = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace"
                    )
                except Exception:
                    pass
            elif ctype == "text/html" and html is None:
                try:
                    html = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace"
                    )
                except Exception:
                    pass
    else:
        try:
            payload = msg.get_payload(decode=True)
            text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html = text
            else:
                plain = text
        except Exception:
            pass

    body = plain if plain is not None else (_strip_html(html) if html else "")
    body = body.strip()
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + "\n\n[... truncated, email is longer than this]"
    return body


def read_recent_emails(n: int = 5, mailbox: str = "INBOX") -> list[dict]:
    """Fetch the n most recent emails, including a plain-text body."""
    address = _require_env("EMAIL_ADDRESS")
    app_password = _require_env("EMAIL_APP_PASSWORD")

    results = []
    with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as imap:
        imap.login(address, app_password)
        imap.select(mailbox)
        status, data = imap.search(None, "ALL")
        if status != "OK":
            raise RuntimeError(f"IMAP search failed: {status}")

        ids = data[0].split()
        recent_ids = ids[-n:] if len(ids) > n else ids

        for eid in reversed(recent_ids):
            status, msg_data = imap.fetch(eid, "(RFC822)")
            if status != "OK":
                continue
            raw = msg_data[0][1]
            msg = email.message_from_bytes(raw)
            results.append(
                {
                    "from": _decode(msg.get("From")),
                    "subject": _decode(msg.get("Subject")),
                    "date": msg.get("Date"),
                    "body": _extract_body(msg),
                }
            )
        imap.close()
        imap.logout()
    return results


def send_email(to: str, subject: str, body: str) -> None:
    """Send a plain-text email."""
    address = _require_env("EMAIL_ADDRESS")
    app_password = _require_env("EMAIL_APP_PASSWORD")

    msg = EmailMessage()
    msg["From"] = address
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
        smtp.starttls()
        smtp.login(address, app_password)
        smtp.send_message(msg)
