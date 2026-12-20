"""Work out a hiring company's own website domain."""
from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from src.filtering.sponsor_registers import normalize_company
from src.utils import host_of

log = logging.getLogger(__name__)

# Hosts that are never a company's own website.
NOT_COMPANY = re.compile(
    r"(linkedin|indeed|glassdoor|google|bayt|seek|hellowork|ziprecruiter|greenhouse|lever\.co|ashbyhq|smartrecruiters|"
    r"workable|myworkday|workday|icims|taleo|successfactors|jobvite|bamboohr|recruitee|teamtailor|personio|arbeitnow|"
    r"remotive|remoteok|naukri|monster|reed\.co|totaljobs|stepstone|xing|facebook|instagram|twitter|x\.com|youtube|"
    r"wikipedia|crunchbase|bloomberg|zoominfo|craft\.co|duckduckgo|bing|yahoo|apple\.com/app|github\.io|medium\.com)",
    re.I)
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "icloud.com",
             "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "mail.com", "yandex.com", "zoho.com",
             "rediffmail.com", "qq.com", "163.com"}
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "ltd", "plc"}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class SearchBlocked(Exception):
    pass


def base_domain(host: str | None) -> str | None:
    """'careers.acme.co.uk' -> 'acme.co.uk'; 'jobs.acme.com' -> 'acme.com'."""
    if not host:
        return None
    parts = host.lower().strip(".").split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else None


def is_company_host(host: str | None) -> bool:
    return bool(host) and not NOT_COMPANY.search(host) and base_domain(host) not in FREE_MAIL


def domains_from_job(company_domain: str | None, urls: list[str | None], description: str) -> list[str]:
    """Candidate company domains from what job sites gave us: website field, own careers URL, emails in the post."""
    out = []
    for host in [company_domain, *(host_of(u) for u in urls)]:
        if is_company_host(host):
            out.append(base_domain(host))
    for m in _EMAIL.finditer(description or ""):
        if is_company_host(m.group(1)):
            out.append(base_domain(m.group(1)))
    return [d for d in dict.fromkeys(out) if d]


def matches_company(domain: str, company: str) -> bool:
    """The domain should contain a meaningful part of the company name (guards against wrong search hits)."""
    label = domain.split(".")[0].replace("-", "")
    tokens = [t for t in normalize_company(company).split() if len(t) >= 3]
    joined = "".join(tokens)
    return bool(tokens) and (joined in label or label in joined or any(t in label for t in tokens if len(t) >= 4))


async def search_domain(client: httpx.AsyncClient, company: str) -> str | None:
    """Find the official website through DuckDuckGo's HTML endpoint (no API key)."""
    resp = await client.post("https://html.duckduckgo.com/html/", data={"q": f"{company} careers official site"})
    if resp.status_code in (202, 403, 429) or "anomaly" in resp.text[:5000].lower():
        raise SearchBlocked(f"DuckDuckGo returned {resp.status_code}")
    resp.raise_for_status()
    for a in BeautifulSoup(resp.text, "html.parser").select("a.result__a"):
        href = a.get("href", "")
        if "uddg=" in href:
            href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
        host = host_of(href)
        if is_company_host(host) and matches_company(base_domain(host), company):
            return base_domain(host)
    return None
