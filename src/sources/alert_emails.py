"""Jobs from job-alert emails in your job-search Gmail (LinkedIn, Indeed, Glassdoor, StepStone, Seek, Bayt, Naukrigulf).

Set up alerts once on those sites, sent to the job Gmail. Every 2 hours the agent reads new alert emails and turns
each job link into a job. Unlike scraping, alert emails can't be blocked, and LinkedIn alerts contain jobs the guest
search never shows. Links that point to LinkedIn/Indeed still go through the company-portal lookup.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import email
import imaplib
import logging
import re
from email.header import decode_header, make_header

import httpx
from bs4 import BeautifulSoup

from src import db
from src.models import JobListing

log = logging.getLogger(__name__)

SENDERS = ("linkedin.com", "indeed.com", "glassdoor.com", "stepstone", "seek.com", "bayt.com", "naukrigulf.com",
           "totaljobs", "reed.co.uk", "monster", "jobsdb", "jobstreet")
JOB_LINK = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/\d+|indeed\.[a-z.]+/(?:rc/clk|viewjob|pagead/clk)|"
                      r"glassdoor\.[a-z.]+/partner/jobListing|glassdoor\.[a-z.]+/job-listing|stepstone\.[a-z.]+/.*stellenangebote|"
                      r"stepstone\.[a-z.]+/job|seek\.com(?:\.au)?/job/\d+|bayt\.com/.*/jobs/|naukrigulf\.com/.*-\d+|"
                      r"reed\.co\.uk/jobs/|totaljobs\.com/job/", re.I)
INTERVAL = dt.timedelta(hours=2)


def _clean_link(url: str) -> str:
    m = re.search(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", url)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    return url.split("&utm_")[0]


def _source(url: str) -> str:
    for name in ("linkedin", "indeed", "glassdoor", "stepstone", "seek", "bayt", "naukrigulf", "reed", "totaljobs"):
        if name in url:
            return f"{name}_alert"
    return "job_alert"


def parse_alert(html: str) -> list[JobListing]:
    out, seen = [], set()
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = a["href"].replace("&amp;", "&")
        title = " ".join(a.get_text(" ", strip=True).split())
        if not JOB_LINK.search(href) or not (4 <= len(title) <= 120) or re.search(
                r"^(view|see|apply)\b|\bview (all|more|job)|see all|\bapply now\b|unsubscribe",
                                                                                     title, re.I):
            continue
        url = _clean_link(href)
        if url in seen:
            continue
        seen.add(url)
        block = a.find_parent(["td", "tr", "table", "div"]) or a.parent
        context = [t for t in (block.get_text("\n", strip=True) if block else "").split("\n") if t and t != title]
        company, location = "Unknown", ""
        if context:
            parts = re.split(r"\s+[·•|–-]\s+", context[0])
            company = parts[0][:80]
            location = parts[1] if len(parts) > 1 else (context[1] if len(context) > 1 else "")
        out.append(JobListing(source=_source(url), external_id=url, url=url, apply_url=url, title=title,
                              company=company or "Unknown", location=location[:80], description=""))
    return out


def _fetch_messages(secrets, since: dt.datetime) -> list[email.message.Message]:
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as imap:
        imap.login(secrets.gmail_address, secrets.gmail_app_password.replace(" ", ""))
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, f'(SINCE {since.strftime("%d-%b-%Y")})')
        out = []
        for num in (data[0] or b"").split()[-300:]:
            _, head = imap.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM)])")
            sender = str(make_header(decode_header(email.message_from_bytes(head[0][1]).get("From", "")))).lower()
            if any(s in sender for s in SENDERS):
                _, parts = imap.fetch(num, "(BODY.PEEK[])")
                out.append(email.message_from_bytes(parts[0][1]))
        return out


def _html(msg: email.message.Message) -> str:
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload:
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return ""


async def fetch(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    from src.config import secrets

    s = secrets()
    last = db.get_setting("alerts:checked_at")
    if not s.gmail_app_password or (last and db.utcnow() - dt.datetime.fromisoformat(last) < INTERVAL):
        return []
    since = dt.datetime.fromisoformat(last) if last else db.utcnow() - dt.timedelta(days=3)
    try:
        messages = await asyncio.to_thread(_fetch_messages, s, since)
    except Exception as exc:
        log.warning("Job-alert emails unavailable: %s", exc)
        return []
    db.set_setting("alerts:checked_at", db.utcnow().isoformat())
    out = [j for m in messages for j in parse_alert(_html(m)) if title_ok(j.title, "")]
    log.info("job alerts: %d emails, %d relevant jobs", len(messages), len(out))
    return out
