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


class Reply(str):
    """Reply text (first lines, quotes removed) plus the headers needed to answer it in the same thread."""
    message_id: str = ""
    subject: str = ""
    refs: str = ""  # In-Reply-To + References of the incoming mail (to match it to what we sent)
    received: dt.datetime | None = None  # UTC, naive

    @classmethod
    def from_message(cls, msg: email.message.Message, text: str) -> "Reply":
        reply = cls(text)
        reply.message_id = (msg.get("Message-ID") or "").strip()
        reply.subject = str(make_header(decode_header(msg.get("Subject", "")))).strip()
        reply.refs = f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"
        try:
            reply.received = email.utils.parsedate_to_datetime(msg["Date"]).astimezone(dt.timezone.utc) \
                .replace(tzinfo=None) if msg.get("Date") else None
        except (TypeError, ValueError):
            reply.received = None
        return reply


@dataclass
class MailboxEvents:
    bounced: set[str] = field(default_factory=set)
    replies: dict[str, Reply] = field(default_factory=dict)  # sender email -> reply (str with headers)
    opted_out: set[str] = field(default_factory=set)  # sender emails


def reply_text(body: str) -> str:
    return "\n".join(line for line in body.splitlines() if not line.startswith(">"))[:1500].strip()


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
            reply = Reply.from_message(msg, reply_text(body))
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


_LINK = re.compile(r"https?://[^\s\"'<>\]]+", re.I)


def find_verification_link(secrets: Secrets, host: str, after: dt.datetime) -> str | None:
    """Blocking. Newest Workday email received after `after` (UTC) with an account-verification link; returns it."""
    since = after.strftime("%d-%b-%Y")
    tenant = host.split(".")[0].lower()
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as imap:
        imap.login(secrets.gmail_address, secrets.gmail_app_password.replace(" ", ""))
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, f'(SINCE {since} FROM "workday")')
        for num in reversed((data[0] or b"").split()[-10:]):
            _, parts = imap.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(parts[0][1])
            received = email.utils.parsedate_to_datetime(msg.get("Date", "")) if msg.get("Date") else None
            if received and received.astimezone(dt.timezone.utc).replace(tzinfo=None) < after - dt.timedelta(seconds=60):
                continue
            link = pick_verification_link(_html_or_text(msg), tenant)
            if link:
                return link
    return None


def pick_verification_link(body: str, tenant: str) -> str | None:
    links = [u.rstrip(".,);") for u in _LINK.findall(body)]
    verify = [u for u in links if re.search(r"verif|activate|confirm", u, re.I) and "myworkday" in u.lower()]
    return next((u for u in verify if tenant in u.lower()), verify[0] if verify else None)


def _html_or_text(msg: email.message.Message) -> str:
    out = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() in ("text/plain", "text/html"):
            payload = part.get_payload(decode=True)
            if payload:
                out.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace").replace("&amp;", "&"))
    return "\n".join(out)
