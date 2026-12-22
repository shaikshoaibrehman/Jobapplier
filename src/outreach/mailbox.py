"""Read the Gmail inbox (IMAP, same app password) for bounces, replies and "no thanks" to cold emails."""
from __future__ import annotations

import datetime as dt
import email
import imaplib
import logging
import re
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.utils import parseaddr

from src.config import Secrets
from src.outreach.domains import base_domain

log = logging.getLogger(__name__)

_OPT_OUT = re.compile(r"^\W*(no|nope|stop|unsubscribe|remove me|not interested|please remove)\b", re.I)
_BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)


@dataclass
class MailboxEvents:
    bounced: set[str] = field(default_factory=set)
    replies: dict[str, str] = field(default_factory=dict)  # sender email -> first lines
    opted_out: set[str] = field(default_factory=set)  # sender emails


def _text(msg: email.message.Message) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_type() in ("text/plain", "message/delivery-status"):
            payload = part.get_payload(decode=True)
            if payload:
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return ""


def classify(messages: list[email.message.Message], sent_to: set[str]) -> MailboxEvents:
    """sent_to: addresses we cold-emailed. Replies from anyone at the same company domain count."""
    events = MailboxEvents()
    sent_domains = {base_domain(a.rsplit("@", 1)[-1]) for a in sent_to}
    for msg in messages:
        sender = parseaddr(str(make_header(decode_header(msg.get("From", "")))))[1].lower()
        body = _text(msg)
        if _BOUNCE_FROM.search(sender) or _BOUNCE_FROM.search(msg.get("Subject", "")):
            events.bounced |= {a for a in sent_to if a in body.lower()}
            continue
        if sender in sent_to or base_domain(sender.rsplit("@", 1)[-1]) in sent_domains:
            reply = "\n".join(line for line in body.splitlines() if not line.startswith(">"))[:500].strip()
            events.replies[sender] = reply
            if _OPT_OUT.search(reply):
                events.opted_out.add(sender)
    return events


def fetch(secrets: Secrets, since_days: int = 30, limit: int = 300) -> list[email.message.Message]:
    """Blocking; run in a thread."""
    since = (dt.date.today() - dt.timedelta(days=since_days)).strftime("%d-%b-%Y")
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as imap:
        imap.login(secrets.gmail_address, secrets.gmail_app_password.replace(" ", ""))
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, f'(SINCE "{since}")')
        ids = data[0].split()[-limit:]
        messages = []
        for msg_id in ids:
            _, parts = imap.fetch(msg_id, "(BODY.PEEK[])")
            if parts and isinstance(parts[0], tuple):
                messages.append(email.message_from_bytes(parts[0][1]))
        return messages


_CODE = re.compile(r"(?:security|verification|confirmation)?\s*code[^:\n]{0,80}[:\s]\s*([A-Za-z0-9]{6,10})\b", re.I)


def find_security_code(secrets: Secrets, sender: str, after: dt.datetime) -> str | None:
    """Blocking. Newest email from `sender` (e.g. greenhouse) received after `after` (UTC) that contains a
    security/verification code; returns the code. Used to finish applications that email a code."""
    since = after.strftime("%d-%b-%Y")
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as imap:
        imap.login(secrets.gmail_address, secrets.gmail_app_password.replace(" ", ""))
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, f'(SINCE {since} FROM "{sender}")')
        for num in reversed((data[0] or b"").split()[-10:]):
            _, parts = imap.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(parts[0][1])
            received = email.utils.parsedate_to_datetime(msg.get("Date", "")) if msg.get("Date") else None
            if received and received.astimezone(dt.timezone.utc).replace(tzinfo=None) < after - dt.timedelta(seconds=60):
                continue
            for match in _CODE.finditer(_text(msg)):
                code = match.group(1)
                if re.search(r"\d", code) or code.isupper():  # skip plain words like "below"
                    return code
    return None
