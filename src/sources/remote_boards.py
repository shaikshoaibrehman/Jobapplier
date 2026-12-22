"""Remote jobs you can do from India (worldwide / APAC / India-eligible): Himalayas, We Work Remotely, Working Nomads.

Remote-worldwide companies hire through employers of record, so no visa is needed; many move people abroad later.
Only postings open to worldwide / Asia / APAC / India candidates are kept.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET

import httpx

from src.models import JobListing
from src.utils import from_iso, html_to_text

log = logging.getLogger(__name__)

SOURCES = ("himalayas", "weworkremotely", "workingnomads")
ELIGIBLE = re.compile(r"worldwide|anywhere|global|asia|apac|india|emea|timezone|utc\s*\+\s*[3-9]", re.I)
WWR_FEEDS = ["https://weworkremotely.com/categories/remote-programming-jobs.rss",
             "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss"]


def eligible(restriction: str | list | None) -> bool:
    """Empty restriction = open to everyone."""
    if not restriction:
        return True
    text = " ".join(restriction) if isinstance(restriction, list) else str(restriction)
    return bool(ELIGIBLE.search(text))


def _listing(source, url, title, company, desc, where, posted=None) -> JobListing:
    return JobListing(source=source, external_id=url, url=url, apply_url=url, title=title.strip()[:150],
                      company=(company or "Unknown").strip()[:100], location=f"Remote ({where or 'Worldwide'})",
                      remote=True, description=desc, posted_at=posted)


async def himalayas(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    try:
        for offset in (0, 100):
            resp = await client.get("https://himalayas.app/jobs/api", params={"limit": 100, "offset": offset},
                                    timeout=30)
            resp.raise_for_status()
            for j in resp.json().get("jobs") or []:
                desc = html_to_text(j.get("description") or j.get("excerpt") or "")
                where = j.get("locationRestrictions") or []
                if not eligible(where) or not title_ok(j.get("title", ""), desc):
                    continue
                url = j.get("applicationLink") or j.get("guid")
                if url and url not in {o.url for o in out}:
                    out.append(_listing("himalayas", url, j["title"], j.get("companyName"), desc,
                                        ", ".join(where) if isinstance(where, list) else str(where),
                                        from_iso(j.get("pubDate"))))
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Himalayas unavailable: %s", exc)
    log.info("himalayas: %d relevant", len(out))
    return out


async def weworkremotely(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    for feed in WWR_FEEDS:
        try:
            resp = await client.get(feed, timeout=30)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except (httpx.HTTPError, ET.ParseError) as exc:
            log.warning("We Work Remotely unavailable: %s", exc)
            continue
        for item in root.iter("item"):
            raw = item.findtext("title") or ""
            company, _, title = raw.partition(":")
            title = title.strip() or raw
            desc = html_to_text(item.findtext("description") or "")
            region = item.findtext("region") or ""
            url = item.findtext("link") or ""
            if url and eligible(region) and title_ok(title, desc):
                out.append(_listing("weworkremotely", url, title, company, desc, region,
                                    from_iso(item.findtext("pubDate"))))
    log.info("weworkremotely: %d relevant", len(out))
    return out


async def workingnomads(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    try:
        resp = await client.get("https://www.workingnomads.com/api/exposed_jobs/", timeout=30)
        resp.raise_for_status()
        jobs = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Working Nomads unavailable: %s", exc)
        return out
    for j in jobs if isinstance(jobs, list) else []:
        desc = html_to_text(j.get("description") or "")
        where = j.get("location") or ""
        if j.get("url") and eligible(where) and title_ok(j.get("title", ""), desc):
            out.append(_listing("workingnomads", j["url"], j["title"], j.get("company_name"), desc, where,
                                from_iso(j.get("pub_date"))))
    log.info("workingnomads: %d relevant", len(out))
    return out


BOARDS = {"himalayas": himalayas, "weworkremotely": weworkremotely, "workingnomads": workingnomads}
