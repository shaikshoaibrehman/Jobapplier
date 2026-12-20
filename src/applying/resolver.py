"""Work out how a job can be applied to: supported ATS form, email, or manual."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

from src.applying.email_apply import detect_apply_email
from src.ats import AUTO_ATS, application_url, detect_ats
from src.utils import USER_AGENT

log = logging.getLogger(__name__)

_NO_FOLLOW = {"linkedin", "indeed", "glassdoor", "google"}
_EMBED = re.compile(
    r"(https?://(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/[^\s\"'<>]+|https?://jobs\.(?:eu\.)?lever\.co/[^\s\"'<>]+|"
    r"https?://jobs\.ashbyhq\.com/[^\s\"'<>]+|https?://(?:jobs|careers)\.smartrecruiters\.com/[^\s\"'<>]+|"
    r"https?://apply\.workable\.com/[^\s\"'<>]+)",
    re.I,
)
_GH_BOARD = re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([\w-]+)", re.I)


@dataclass
class Resolution:
    method: str  # ats | email | manual
    ats: str | None = None
    url: str | None = None
    email: str | None = None
    reason: str = ""


def _ats_resolution(ats: str, token: str, job_id: str, explicit_url: str | None = None) -> Resolution:
    explicit = ats == "smartrecruiters" and explicit_url and "oneclick" in explicit_url
    return Resolution("ats", ats, explicit_url if explicit else application_url(ats, token, job_id))


async def _follow(client: httpx.AsyncClient, url: str):
    try:
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        log.warning("Could not follow job link %s: %s", url, exc)
        return None, ""
    return str(resp.url), resp.text if "html" in resp.headers.get("content-type", "") else ""


async def resolve(job, client: httpx.AsyncClient | None = None) -> Resolution:
    if job.ats_type in AUTO_ATS and job.ats_token and job.ats_job_id:
        return _ats_resolution(job.ats_type, job.ats_token, job.ats_job_id, job.apply_url)

    email = detect_apply_email(job.description, [job.apply_email] if job.apply_email else None)
    other_ats = None
    own_client = client is None
    client = client or httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30, follow_redirects=True,
                                         max_redirects=6)
    try:
        for candidate in filter(None, dict.fromkeys([job.apply_url, job.url])):
            ref = detect_ats(candidate)
            if ref and ref.ats in AUTO_ATS and ref.token and ref.job_id:
                return _ats_resolution(ref.ats, ref.token, ref.job_id, candidate)
            if ref and ref.ats in _NO_FOLLOW:
                other_ats = other_ats or ref.ats
                continue
            final_url, body = await _follow(client, candidate)
            if not final_url:
                continue
            job.final_url = final_url
            ref = detect_ats(final_url)
            if ref and ref.ats in AUTO_ATS and ref.token and ref.job_id:
                return _ats_resolution(ref.ats, ref.token, ref.job_id, final_url)
            if ref and ref.ats == "greenhouse" and ref.job_id and (board := _GH_BOARD.search(body)):
                return _ats_resolution("greenhouse", board.group(1), ref.job_id)
            embedded = {ref for link in _EMBED.findall(body)
                        if (ref := detect_ats(link.replace("&amp;", "&")))
                        and ref.ats in AUTO_ATS and ref.token and ref.job_id}
            if len(embedded) == 1:
                ref = embedded.pop()
                return _ats_resolution(ref.ats, ref.token, ref.job_id)
            if len(embedded) > 1:
                log.info("Ambiguous: %d different ATS job links on %s, not guessing", len(embedded), final_url)
            if ref:
                other_ats = other_ats or ref.ats
    finally:
        if own_client:
            await client.aclose()

    if email:
        return Resolution("email", email=email, url=job.url)
    if other_ats:
        return Resolution("manual", other_ats, job.apply_url or job.url, reason=f"{other_ats} (auto-apply not supported)")
    return Resolution("manual", None, job.apply_url or job.url, reason="company career site (no supported ATS found)")
