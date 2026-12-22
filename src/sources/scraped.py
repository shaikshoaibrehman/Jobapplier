"""HTML job boards without an API (Naukrigulf, GulfTalent, Wellfound).

Search pages are read like a visitor would, with pauses. Each site hardcodes its own geography. When a site
blocks us (403/429/CAPTCHA page) it is paused for 3 hours. Card selectors are tolerant (several class names per
field) because the sites change markup; every run logs how many cards were parsed, so a selector that stopped
matching shows up as "0 cards parsed" in the log.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from src import db
from src.models import JobListing

log = logging.getLogger(__name__)

COOLDOWN_HOURS = 3
GULF = ["UAE", "Saudi Arabia", "Qatar", "Kuwait", "Bahrain", "Oman"]


@dataclass
class Site:
    name: str
    base: str
    url: str  # format with {kw} and {loc} (already URL-encoded / slugged)
    locations: list[str]
    card: str
    title: str
    company: str
    location: str
    description: str
    max_keywords: int = 3


SITES = {
    "naukrigulf": Site(
        "naukrigulf", "https://www.naukrigulf.com", "https://www.naukrigulf.com/{kw}-jobs-in-{loc}", GULF,
        card=".ng-box.srp-tuple, .ng-job-tuple, .job-tuple, article.srp-tuple, div[class*='tuple']",
        title="a.info-position, a.designation, a.job-title, h2 a, h3 a, a[class*='title']",
        company=".info-org, .org-name, .company-name, [class*='company'], [class*='org']",
        location=".info-loc, .loc, .location, [class*='loc']",
        description=".info-desc, .job-description, .job-desc, [class*='desc']"),
    "gulftalent": Site(
        "gulftalent", "https://www.gulftalent.com", "https://www.gulftalent.com/{loc}/jobs/title/{kw}", GULF,
        card=".job-item, .vacancy-box, li[class*='job'], div[class*='job-listing'], article",
        title="a.job-title, h2 a, h3 a, a[class*='title'], a[href*='/jobs/']",
        company=".company-name, [class*='company'], [class*='employer']",
        location=".location, [class*='location']",
        description=".job-description, .summary, [class*='desc']"),
    "wellfound": Site(
        "wellfound", "https://wellfound.com", "https://wellfound.com/role/r/{kw}", ["Remote"],
        card="[data-test='StartupResult'], .job-listing, div[class*='JobSearchResult'], div[class*='styles_result']",
        title="a[href*='/jobs/'], h2 a, h3 a, a[class*='title']",
        company="h2, [class*='companyName'], [class*='startup']",
        location="[class*='location'], [class*='Location']",
        description="[class*='description'], [class*='pitch']", max_keywords=2),
}


def _slug(text: str) -> str:
    return "-".join(text.lower().replace("/", " ").split())


def cooling(name: str) -> bool:
    until = db.get_setting(f"cooldown:{name}")
    return bool(until) and dt.datetime.fromisoformat(until) > db.utcnow()


def _block(name: str, why: str) -> None:
    db.set_setting(f"cooldown:{name}", (db.utcnow() + dt.timedelta(hours=COOLDOWN_HOURS)).isoformat())
    log.warning("%s is blocking us (%s); pausing it for %dh", name, why, COOLDOWN_HOURS)


def _text(card, selector: str) -> str:
    node = card.select_one(selector)
    return node.get_text(" ", strip=True) if node else ""


def parse(site: Site, html: str, loc: str) -> list[JobListing]:
    out = []
    for card in BeautifulSoup(html, "html.parser").select(site.card):
        link = card.select_one(site.title)
        if not link or not link.get("href"):
            continue
        title = link.get_text(" ", strip=True)
        if not title:
            continue
        url = urljoin(site.base, link["href"].split("?")[0])
        where = _text(card, site.location)
        out.append(JobListing(
            source=site.name, external_id=url, url=url, apply_url=url, title=title,
            company=_text(card, site.company) or "Unknown",
            location=f"{where}, {loc}" if where and loc.lower() not in where.lower() else (where or loc),
            description=_text(card, site.description), remote=loc == "Remote"))
    return out


async def fetch(name: str, client: httpx.AsyncClient, keywords: list[str], title_ok,
                delay: float = 2.0) -> list[JobListing]:
    site = SITES[name]
    if cooling(name) or not db.switch_on(name):
        return []
    listings, seen, parsed = [], set(), 0
    for kw in keywords[: site.max_keywords]:
        for loc in site.locations:
            await asyncio.sleep(delay)
            url = site.url.format(kw=_slug(kw), loc=_slug(loc))
            try:
                resp = await client.get(url, timeout=30, follow_redirects=True)
            except httpx.HTTPError as exc:
                log.info("%s request failed: %s", name, exc)
                continue
            head = resp.text[:3000].lower()
            if resp.status_code in (403, 429) or "captcha" in head or "are you a robot" in head:
                _block(name, f"HTTP {resp.status_code}")
                return listings
            cards = parse(site, resp.text, loc) if resp.status_code == 200 else []
            parsed += len(cards)
            for job in cards:
                if job.url not in seen and title_ok(job.title, job.description):
                    seen.add(job.url)
                    listings.append(job)
    log.info("%s: %d cards parsed, %d relevant", name, parsed, len(listings))
    return listings


def board(name: str):
    async def fetcher(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
        return await fetch(name, client, keywords, title_ok)
    fetcher.__name__ = name
    return fetcher
