"""Scan a company's own public pages for HR/recruiting email addresses the company publishes."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from src.outreach.domains import base_domain
from src.utils import host_of

log = logging.getLogger(__name__)

PAGES = ["", "careers", "jobs", "join-us", "work-with-us", "contact", "contact-us", "about"]
MAX_PAGES = 8
_LINK_WORDS = re.compile(r"career|jobs|join|work with|contact|vacanc|hiring|recruit", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ROLE = re.compile(r"^(careers?|jobs?|hr|recruit\w*|talent\w*|hiring|people|cv|cvs|apply|applications?|join\w*|"
                   r"work|resumes?|staffing|humanresources|human\.resources|vacanc\w*|opportunities)([._+-].*)?$", re.I)
_GENERAL = re.compile(r"^(info|hello|contact|office|enquiries|inquiries|admin|team|mail)([._+-].*)?$", re.I)
_JUNK = re.compile(r"^(no-?reply|donotreply|do-not-reply|privacy|gdpr|dpo|abuse|security|press|media|pr|legal|"
                   r"billing|invoices?|accounts?|finance|sales|marketing|support|help|helpdesk|webmaster|postmaster|"
                   r"investors?|ir|compliance|partners?|newsletter|unsubscribe|example|test|user|name|email|your)"
                   r"([._+-].*)?$", re.I)
_RECRUIT_CONTEXT = re.compile(r"recruit|talent|hiring|human resources|\bhr\b|people (team|partner|operations)|career",
                              re.I)
PRIORITY = {"role": 0, "named": 1, "job_post": 2, "general": 3}


@dataclass
class FoundEmail:
    email: str
    kind: str  # role | named | general
    source_url: str


@dataclass
class ScanResult:
    emails: list[FoundEmail] = field(default_factory=list)
    about: str = ""
    error: str | None = None


def deobfuscate(text: str) -> str:
    text = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text, flags=re.I)
    return re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", text, flags=re.I)


def classify(email: str, site_domain: str, context: str, named_allowed: bool) -> str | None:
    local, _, host = email.lower().rpartition("@")
    if base_domain(host) != base_domain(site_domain) or re.search(r"\.(png|jpe?g|gif|svg|webp)$", host):
        return None
    if _JUNK.match(local):
        return None
    if _ROLE.match(local):
        return "role"
    if _GENERAL.match(local):
        return "general"
    if named_allowed and _RECRUIT_CONTEXT.search(context):
        return "named"  # a person the company itself lists for recruiting
    return None


def extract(html: str, url: str, site_domain: str, named_allowed: bool) -> list[FoundEmail]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    found: dict[str, FoundEmail] = {}
    # Context = the email's own block (paragraph / list item / table cell), so a recruiter label next to one
    # person never makes the neighbouring press or sales contact look like a recruiter.
    candidates = [(a["href"][7:].split("?")[0], _block_text(a))
                  for a in soup.find_all("a", href=True) if a["href"].lower().startswith("mailto:")]
    for node in soup.find_all(string=_EMAIL_LOOSE):
        block = deobfuscate(_block_text(node))
        candidates += [(m.group(0), block) for m in _EMAIL.finditer(deobfuscate(str(node)))]
    for email, context in candidates:
        email = email.strip().strip(".").lower()
        if not _EMAIL.fullmatch(email) or email in found:
            continue
        if kind := classify(email, site_domain, context, named_allowed):
            found[email] = FoundEmail(email, kind, url)
    return list(found.values())


_EMAIL_LOOSE = re.compile(r"@|\[\s*at\s*\]|\(\s*at\s*\)", re.I)
_BLOCKS = ("p", "li", "td", "th", "dd", "dt", "address", "div", "section")


def _block_text(node) -> str:
    parent = node if getattr(node, "name", None) in _BLOCKS else node.find_parent(_BLOCKS)
    return (parent or node).get_text(" ") if hasattr(parent or node, "get_text") else str(node)


def _about(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", attrs={"name": re.compile("^description$", re.I)}) or \
        soup.find("meta", attrs={"property": "og:description"})
    text = (meta.get("content") if meta else "") or (soup.title.get_text() if soup.title else "")
    return " ".join(text.split())[:300]


async def scan_domain(client: httpx.AsyncClient, domain: str, named_allowed: bool, delay: float = 1.0) -> ScanResult:
    result = ScanResult()
    try:
        home = await client.get(f"https://{domain}/")
    except httpx.HTTPError as exc:
        result.error = f"{type(exc).__name__}: {exc}"[:200]
        return result
    if home.status_code >= 400:
        result.error = f"HTTP {home.status_code}"
        return result
    result.about = _about(home.text)
    base = str(home.url)
    pages = [urljoin(base, p) for p in PAGES[1:]]
    for a in BeautifulSoup(home.text, "html.parser").find_all("a", href=True):
        link = urljoin(base, a["href"])
        if _LINK_WORDS.search(f"{a.get_text(' ')} {a['href']}") and base_domain(host_of(link)) == base_domain(domain):
            pages.insert(0, link.split("#")[0])
    found: dict[str, FoundEmail] = {e.email: e for e in extract(home.text, base, domain, named_allowed)}
    for url in list(dict.fromkeys(pages))[: MAX_PAGES - 1]:
        await asyncio.sleep(delay)
        try:
            resp = await client.get(url)
        except httpx.HTTPError:
            continue
        if resp.status_code < 400 and "html" in resp.headers.get("content-type", "html"):
            for e in extract(resp.text, str(resp.url), domain, named_allowed):
                found.setdefault(e.email, e)
    result.emails = sorted(found.values(), key=lambda e: PRIORITY[e.kind])
    return result
