"""Public job-board APIs: Arbeitnow (EU, visa-friendly), Remotive, RemoteOK."""
from __future__ import annotations

import httpx

from src.ats import detect_ats
from src.models import JobListing
from src.sources import alert_emails, gov_boards, hn_hiring, remote_boards, scraped
from src.utils import from_iso, from_timestamp, html_to_text


ARBEITNOW_PAGES = 3
REMOTIVE_LIMIT = 50


def _with_ats(listing: JobListing) -> JobListing:
    if ref := detect_ats(listing.apply_url or listing.url):
        listing.ats_type, listing.ats_token, listing.ats_job_id = ref
    return listing


async def arbeitnow(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    for page in range(1, ARBEITNOW_PAGES + 1):
        resp = await client.get("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        resp.raise_for_status()
        data = resp.json().get("data") or []
        if not data:
            break
        for j in data:
            desc = html_to_text(j.get("description"))
            if not title_ok(j.get("title", ""), desc):
                continue
            if j.get("visa_sponsorship"):
                desc += "\n\nVisa sponsorship available."
            out.append(_with_ats(JobListing(
                source="arbeitnow", external_id=j.get("slug"), url=j.get("url", ""), title=j["title"],
                company=j.get("company_name") or "Unknown", location=j.get("location") or "",
                remote=bool(j.get("remote")), description=desc, posted_at=from_timestamp(j.get("created_at")),
            )))
    return out


async def remotive(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out, seen = [], set()
    for kw in keywords:
        resp = await client.get("https://remotive.com/api/remote-jobs", params={"search": kw, "limit": REMOTIVE_LIMIT})
        resp.raise_for_status()
        for j in resp.json().get("jobs", []):
            job_id = str(j.get("id") or "")
            if not job_id or job_id in seen or not title_ok(j.get("title", ""), html_to_text(j.get("description"))):
                continue
            seen.add(job_id)
            out.append(_with_ats(JobListing(
                source="remotive", external_id=str(j.get("id")), url=j.get("url", ""), title=j["title"],
                company=j.get("company_name") or "Unknown",
                location=f"Remote ({j.get('candidate_required_location') or 'Anywhere'})", remote=True,
                description=html_to_text(j.get("description")), posted_at=from_iso(j.get("publication_date")),
            )))
    return out


async def remoteok(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    resp = await client.get("https://remoteok.com/api")
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise ValueError(f"RemoteOK returned {type(data).__name__}, expected a list")
    out = []
    # The first element is a legal notice, not a job; filtering on "position" handles it even if it's dropped.
    for j in data:
        title = (j.get("position") or "") if isinstance(j, dict) else ""
        if not title or not title_ok(title, html_to_text(j.get("description"))):
            continue
        out.append(_with_ats(JobListing(
            source="remoteok", external_id=str(j.get("id")), url=j.get("url", ""), apply_url=j.get("apply_url"),
            title=title, company=j.get("company") or "Unknown", location=f"Remote ({j.get('location') or 'Anywhere'})",
            remote=True, description=html_to_text(j.get("description")), posted_at=from_timestamp(j.get("epoch")),
        )))
    return out


BOARDS = {"arbeitnow": arbeitnow, "remotive": remotive, "remoteok": remoteok,
          **{name: scraped.board(name) for name in scraped.SITES}, **gov_boards.BOARDS,
          "hn_hiring": hn_hiring.fetch, **remote_boards.BOARDS,
          "job_alerts": alert_emails.fetch}
