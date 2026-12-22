"""Hacker News monthly "Ask HN: Who is hiring?" thread (public Algolia HN API), once a day.

Keeps posts that offer visa sponsorship / relocation and match your titles, skips "no visa" / "US only" posts.
Each kept post becomes a job: a supported ATS link is auto-applied, an email address gets an email application,
anything else goes through the company-portal lookup or to you.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

import httpx

from src import db
from src.ats import AUTO_ATS, detect_ats
from src.models import JobListing
from src.utils import html_to_text

log = logging.getLogger(__name__)

SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
ITEM = "https://hn.algolia.com/api/v1/items/{id}"
VISA = re.compile(r"\bvisa\b|sponsor|relocat", re.I)
NO_VISA = re.compile(r"no visa|not (offer|provide|able to) (visa|sponsor)|no sponsorship|unable to sponsor|"
                     r"us citizens? only|must be (a )?us|us only|usa only|u\.s\. only|onsite in us", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
URL = re.compile(r"https?://[^\s<>\"')]+")


def parse_post(html: str) -> dict | None:
    text = html_to_text(html.replace("<p>", "\n"))
    if not text.strip():
        return None
    head = text.strip().splitlines()[0]
    parts = [p.strip() for p in head.split("|")]
    if len(parts) < 2:
        return None
    links = [u.rstrip(".,;") for u in URL.findall(html.replace("&#x2F;", "/").replace("&amp;", "&"))]
    emails = [e.rstrip(".") for e in EMAIL.findall(text.replace(" [at] ", "@").replace("(at)", "@"))]
    roles = [p for p in parts[1:] if re.search(r"engineer|developer|scientist|programmer|architect|lead", p, re.I)]
    location = next((p for p in parts[1:] if re.search(r"remote|onsite|on-site|hybrid|,|london|berlin|amsterdam|"
                                                       r"dublin|singapore|dubai|europe|eu\b", p, re.I)), "")
    return {"company": re.sub(r"\(.*?\)", "", parts[0]).strip()[:80], "roles": roles or [parts[1]], "location": location,
            "text": text, "links": links, "emails": emails}


async def fetch(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    last = db.get_setting("hn:checked_at")
    if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=20):
        return []
    try:
        resp = await client.get(SEARCH, params={"tags": "story,author_whoishiring", "query": "who is hiring",
                                                "hitsPerPage": 5}, timeout=30)
        resp.raise_for_status()
        story = next((h for h in resp.json().get("hits", []) if "who is hiring" in (h.get("title") or "").lower()), None)
        if not story:
            return []
        thread = await client.get(ITEM.format(id=story["objectID"]), timeout=60)
        thread.raise_for_status()
        posts = thread.json().get("children") or []
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("Hacker News hiring thread unavailable: %s", exc)
        return []
    db.set_setting("hn:checked_at", db.utcnow().isoformat())
    out = []
    for post in posts:
        html = post.get("text") or ""
        if not VISA.search(html) or NO_VISA.search(html):
            continue
        info = parse_post(html)
        if not info:
            continue
        for role in info["roles"][:3]:
            if not title_ok(role, info["text"]):
                continue
            ats_link = next((u for u in info["links"] if (r := detect_ats(u)) and r.ats in AUTO_ATS), None)
            url = ats_link or next(iter(info["links"]), None) or f"https://news.ycombinator.com/item?id={post['id']}"
            desc = info["text"]
            if info["emails"] and not ats_link:
                desc += f"\n\nApply: send your CV to {info['emails'][0]}"  # picked up by email-apply detection
            out.append(JobListing(
                source="hn_hiring", external_id=f"{post['id']}:{role[:40]}", url=url, apply_url=ats_link or url,
                title=role[:120], company=info["company"] or "Unknown", location=info["location"] or "Remote",
                remote="remote" in info["location"].lower(), description=desc))
    log.info("hn_hiring: %d posts, %d relevant", len(posts), len(out))
    return out
