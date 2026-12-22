"""Official public job-board APIs of applicant-tracking systems. Free, no auth, stable."""
from __future__ import annotations

import asyncio
import logging

import httpx

from src import db
from src.ats import application_url
from src.models import JobListing
from src.utils import from_iso, from_timestamp, html_to_text

log = logging.getLogger(__name__)


SR_MAX_PAGES = 5  # 500 postings per company per cycle; large employers have thousands


class NotFound(Exception):
    pass


def _pretty(token: str) -> str:
    return token.replace("-", " ").replace("_", " ").title()


async def _get_json(client: httpx.AsyncClient, url: str, **kwargs):
    resp = await client.get(url, **kwargs)
    if resp.status_code == 404:
        raise NotFound(url)
    resp.raise_for_status()
    return resp.json()


async def greenhouse(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    data = await _get_json(client, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", params={"content": "true"})
    out = []
    for j in data.get("jobs", []):
        if not title_ok(j.get("title", ""), html_to_text(j.get("content"))):
            continue
        company = (j.get("company_name") or _pretty(token)).strip()
        out.append(JobListing(
            source="greenhouse", external_id=str(j["id"]), url=j.get("absolute_url") or "",
            apply_url=application_url("greenhouse", token, str(j["id"])), title=j["title"], company=company,
            location=(j.get("location") or {}).get("name", ""), description=html_to_text(j.get("content")),
            posted_at=from_iso(j.get("first_published") or j.get("updated_at")),
            ats_type="greenhouse", ats_token=token, ats_job_id=str(j["id"]),
        ))
    return out


async def lever(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    data = await _get_json(client, f"https://api.lever.co/v0/postings/{token}", params={"mode": "json"})
    out = []
    for j in data:
        if not title_ok(j.get("text", ""), j.get("descriptionPlain") or ""):
            continue
        cats = j.get("categories") or {}
        lists = "\n\n".join(f"{x.get('text', '')}\n{html_to_text(x.get('content'))}" for x in j.get("lists") or [])
        desc = "\n\n".join(filter(None, [j.get("descriptionPlain"), lists, j.get("additionalPlain")]))
        out.append(JobListing(
            source="lever", external_id=j["id"], url=j.get("hostedUrl", ""), apply_url=j.get("applyUrl"),
            title=j["text"], company=_pretty(token), location=cats.get("location") or "",
            remote=(j.get("workplaceType") == "remote"), description=desc,
            posted_at=from_timestamp(j.get("createdAt")), ats_type="lever", ats_token=token, ats_job_id=j["id"],
        ))
    return out


async def ashby(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    try:
        data = await _get_json(client, f"https://api.ashbyhq.com/posting-api/job-board/{token}")
    except (NotFound, httpx.HTTPStatusError) as exc:
        log.info("Ashby posting API failed for %s (%s), trying board-page endpoint", token, exc)
        return await _ashby_board_page(client, token, title_ok)
    out = []
    for j in data.get("jobs", []):
        if not title_ok(j.get("title", ""), j.get("descriptionPlain") or ""):
            continue
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")) or ""
        location = ", ".join(filter(None, [j.get("location"), country]))
        job_id = j.get("id") or j.get("jobUrl", "").rstrip("/").split("/")[-1]
        out.append(JobListing(
            source="ashby", external_id=job_id, url=j.get("jobUrl", ""), apply_url=j.get("applyUrl"),
            title=j["title"], company=_pretty(token), location=location, remote=bool(j.get("isRemote")),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            posted_at=from_iso(j.get("publishedAt")), ats_type="ashby", ats_token=token, ats_job_id=job_id,
        ))
    return out


async def _ashby_board_page(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    """Fallback: the endpoint behind jobs.ashbyhq.com board pages. Undocumented, so parsed defensively;
    it has no descriptions, so visa detection relies on the sponsor registers / country rules."""
    data = await _get_json(client, "https://jobs.ashbyhq.com/api/non-authenticated-open-job-board",
                           params={"organizationId": token})
    postings = (data.get("jobPostings") or data.get("jobs") or []) if isinstance(data, dict) else []
    out = []
    for j in postings:
        title = j.get("title") or ""
        job_id = j.get("id") or j.get("jobPostingId")
        if not title or not job_id or not title_ok(title):
            continue
        out.append(JobListing(
            source="ashby", external_id=job_id, url=f"https://jobs.ashbyhq.com/{token}/{job_id}", title=title,
            company=_pretty(token), location=j.get("locationName") or j.get("location") or "",
            remote=bool(j.get("isRemote")), description=j.get("descriptionPlain") or "",
            posted_at=from_iso(j.get("publishedDate") or j.get("publishedAt")),
            ats_type="ashby", ats_token=token, ats_job_id=job_id,
        ))
    return out


async def smartrecruiters(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    base = f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
    postings: list[dict] = []
    for page in range(SR_MAX_PAGES):
        data = await _get_json(client, base, params={"limit": 100, "offset": page * 100})
        content = data.get("content") or []
        postings += content
        if not content or len(postings) >= int(data.get("totalFound") or 0):
            break
    known = {r.ats_job_id for r in db.Job.select(db.Job.ats_job_id).where(
        db.Job.ats_type == "smartrecruiters", db.Job.ats_token == token)}
    matched = [j for j in postings if title_ok(j.get("name", "")) and str(j["id"]) not in known]
    sem = asyncio.Semaphore(5)

    async def detail_of(job_id):
        async with sem:
            return await _get_json(client, f"{base}/{job_id}")

    details = await asyncio.gather(*(detail_of(j["id"]) for j in matched), return_exceptions=True)
    out = []
    for j, detail in zip(matched, details):
        if isinstance(detail, Exception):
            log.warning("SmartRecruiters detail failed for %s/%s: %s", token, j["id"], detail)
            continue
        sections = ((detail.get("jobAd") or {}).get("sections")) or {}
        desc = "\n\n".join(html_to_text((sections.get(k) or {}).get("text"))
                           for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
        loc = j.get("location") or {}
        out.append(JobListing(
            source="smartrecruiters", external_id=str(j["id"]),
            url=detail.get("postingUrl") or f"https://jobs.smartrecruiters.com/{token}/{j['id']}",
            apply_url=detail.get("applyUrl"), title=j["name"], company=(j.get("company") or {}).get("name") or _pretty(token),
            location=", ".join(filter(None, [loc.get("city"), loc.get("country", "").upper()])),
            country_code=(loc.get("country") or "").upper() or None, remote=bool(loc.get("remote")),
            description=desc, posted_at=from_iso(j.get("releasedDate")),
            ats_type="smartrecruiters", ats_token=token, ats_job_id=str(j["id"]),
        ))
    return out


async def workable(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    data = await _get_json(client, f"https://apply.workable.com/api/v1/widget/accounts/{token}", params={"details": "true"})
    out = []
    for j in data.get("jobs", []):
        if not title_ok(j.get("title", ""), html_to_text(j.get("description"))):
            continue
        shortcode = j.get("shortcode") or j.get("url", "").rstrip("/").split("/")[-1]
        out.append(JobListing(
            source="workable", external_id=shortcode, url=j.get("url") or f"https://apply.workable.com/{token}/j/{shortcode}/",
            apply_url=j.get("application_url"), title=j["title"], company=data.get("name") or _pretty(token),
            location=", ".join(filter(None, [j.get("city"), j.get("country")])), remote=bool(j.get("telecommuting")),
            description=html_to_text(j.get("description")), posted_at=from_iso(j.get("published_on")),
            ats_type="workable", ats_token=token, ats_job_id=shortcode,
        ))
    return out


async def personio(client: httpx.AsyncClient, token: str, title_ok) -> list[JobListing]:
    """Personio's public XML job feed (common in Germany, Netherlands, Spain, Austria)."""
    import xml.etree.ElementTree as ET

    resp = await client.get(f"https://{token}.jobs.personio.de/xml", params={"language": "en"})
    if resp.status_code == 404 or "<position" not in resp.text:
        raise NotFound(token)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    out = []
    for pos in root.iter("position"):
        get = lambda tag, p=pos: (p.findtext(tag) or "").strip()  # noqa: E731
        job_id, title = get("id"), get("name")
        description = html_to_text(" ".join((d.findtext("value") or "") for d in pos.iter("jobDescription")))
        if not job_id or not title or not title_ok(title, description):
            continue
        offices = [o.text.strip() for o in pos.iter("office") if o.text]
        url = f"https://{token}.jobs.personio.de/job/{job_id}"
        out.append(JobListing(
            source="personio", external_id=job_id, url=url, apply_url=application_url("personio", token, job_id),
            title=title, company=get("subcompany") or _pretty(token), location=", ".join(dict.fromkeys(offices)),
            description=description, posted_at=from_iso(get("createdAt")),
            ats_type="personio", ats_token=token, ats_job_id=job_id,
        ))
    return out


FETCHERS = {
    "personio": personio,
    "greenhouse": greenhouse,
    "lever": lever,
    "ashby": ashby,
    "smartrecruiters": smartrecruiters,
    "workable": workable,
}


async def fetch_company(client: httpx.AsyncClient, ats: str, token: str, title_ok,
                        sem: asyncio.Semaphore) -> list[JobListing]:
    async with sem:
        return await FETCHERS[ats](client, token, title_ok)
