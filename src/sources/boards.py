"""Public job-board APIs: Arbeitnow (EU, visa-friendly), Remotive, RemoteOK."""
from __future__ import annotations

import httpx

from src.ats import detect_ats
from src.models import JobListing
from src.utils import from_iso, from_timestamp, html_to_text


def _with_ats(listing: JobListing) -> JobListing:
    if ref := detect_ats(listing.apply_url or listing.url):
        listing.ats_type, listing.ats_token, listing.ats_job_id = ref
    return listing


async def arbeitnow(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    for page in (1, 2, 3):
        resp = await client.get("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        resp.raise_for_status()
        for j in resp.json().get("data", []):
            if not title_ok(j.get("title", "")):
                continue
            desc = html_to_text(j.get("description"))
            if j.get("visa_sponsorship"):
                desc += "\n\nVisa sponsorship available."
            out.append(_with_ats(JobListing(
                source="arbeitnow", external_id=j.get("slug"), url=j.get("url", ""), title=j["title"],
                company=j.get("company_name") or "Unknown", location=j.get("location") or "",
                remote=bool(j.get("remote")), description=desc, posted_at=from_timestamp(j.get("created_at")),
            )))
    return out


async def remotive(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out = []
    for kw in keywords:
        resp = await client.get("https://remotive.com/api/remote-jobs", params={"search": kw, "limit": 50})
        resp.raise_for_status()
        for j in resp.json().get("jobs", []):
            if not title_ok(j.get("title", "")):
                continue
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
    out = []
    for j in resp.json()[1:]:
        title = j.get("position") or ""
        if not title or not title_ok(title):
            continue
        out.append(_with_ats(JobListing(
            source="remoteok", external_id=str(j.get("id")), url=j.get("url", ""), apply_url=j.get("apply_url"),
            title=title, company=j.get("company") or "Unknown", location=f"Remote ({j.get('location') or 'Anywhere'})",
            remote=True, description=html_to_text(j.get("description")), posted_at=from_timestamp(j.get("epoch")),
        )))
    return out


BOARDS = {"arbeitnow": arbeitnow, "remotive": remotive, "remoteok": remoteok}
