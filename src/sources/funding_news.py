"""Startups that just raised money hire fast: read startup-news RSS feeds once a day, take company names from
"X raises / secures ..." headlines, and look for their Greenhouse / Lever / Ashby / Personio board (origin "funding")."""
from __future__ import annotations

import datetime as dt
import logging
import re
import xml.etree.ElementTree as ET

import httpx

from src import db
from src.sources import ats_discovery

log = logging.getLogger(__name__)

FEEDS = ["https://www.eu-startups.com/feed/", "https://tech.eu/feed/", "https://www.wamda.com/feed",
         "https://e27.co/feed/", "https://techcrunch.com/category/startups/feed/"]
RAISE = re.compile(r"^(?:[A-Z][\w.]*\s+(?:startup|scaleup|fintech|healthtech|AI startup)\s+)?"
                   r"([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,3})\s+(?:raises|secures|lands|closes|bags|nabs|gets|"
                   r"announces|completes)\b.*?(?:funding|round|seed|series|million|€|\$|£|m\b)", re.I)


def companies_from_headlines(titles: list[str]) -> list[str]:
    out = []
    for title in titles:
        m = RAISE.search(title.strip())
        if m:
            name = re.sub(r"^(?:the|berlin|london|paris|dubai|uk|german|french|dutch)[- ]based\s+", "", m.group(1),
                          flags=re.I).strip()
            if 2 <= len(name) <= 40:
                out.append(name)
    return list(dict.fromkeys(out))


async def run(client: httpx.AsyncClient, limit: int = 25) -> list[tuple[str, str, str]]:
    last = db.get_setting("funding:checked_at")
    if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=20):
        return []
    db.set_setting("funding:checked_at", db.utcnow().isoformat())
    headlines = []
    for feed in FEEDS:
        try:
            resp = await client.get(feed, timeout=30)
            resp.raise_for_status()
            headlines += [i.findtext("title") or "" for i in ET.fromstring(resp.content).iter("item")]
        except (httpx.HTTPError, ET.ParseError) as exc:
            log.info("Funding feed %s unavailable: %s", feed, exc)
    names = companies_from_headlines(headlines)[:limit]
    if not names:
        return []
    added = await ats_discovery.discover(client, {n: set() for n in names}, len(names), origin="funding")
    log.info("funding_news: %d headlines, %d companies, %d boards found", len(headlines), len(names), len(added))
    return added
