"""LinkedIn / Indeed / Glassdoor / Google Jobs via python-jobspy (public guest listings, no login)."""
from __future__ import annotations

import datetime as dt
import logging
import math

from src.ats import detect_ats
from src.models import JobListing

log = logging.getLogger(__name__)


def _clean(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return value


def _to_datetime(value) -> dt.datetime | None:
    value = _clean(value)
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    return None


def _emails(value) -> list[str]:
    value = _clean(value)
    if not value:
        return []
    if isinstance(value, str):
        return [e.strip() for e in value.split(",") if "@" in e]
    return [str(e) for e in value if "@" in str(e)]


def to_listing(row: dict, site: str) -> JobListing | None:
    url = _clean(row.get("job_url"))
    title = _clean(row.get("title"))
    if not url or not title:
        return None
    direct = _clean(row.get("job_url_direct"))
    ref = detect_ats(direct) or detect_ats(url)
    return JobListing(
        source=site,
        external_id=str(_clean(row.get("id")) or url),
        url=url,
        apply_url=direct,
        title=title,
        company=_clean(row.get("company")) or "Unknown",
        location=_clean(row.get("location")) or "",
        remote=bool(_clean(row.get("is_remote"))),
        description=_clean(row.get("description")) or "",
        posted_at=_to_datetime(row.get("date_posted")),
        ats_type=ref.ats if ref else None,
        ats_token=ref.token if ref else None,
        ats_job_id=ref.job_id if ref else None,
        emails=_emails(row.get("emails")),
    )


def google_time_phrase(hours_old: int) -> str:
    if hours_old <= 24:
        return "since yesterday"
    if hours_old <= 72:
        return "in the last 3 days"
    return "in the last week" if hours_old <= 168 else "in the last month"


def fetch(sites: list[str], keyword: str, location: str, results: int, hours_old: int) -> tuple[list[JobListing], list[str]]:
    """Blocking; call via asyncio.to_thread. Each site is isolated so one failure doesn't stop the others."""
    from jobspy import scrape_jobs

    listings: list[JobListing] = []
    errors: list[str] = []
    for site in sites:
        kwargs = dict(site_name=[site], search_term=keyword, location=location, results_wanted=results,
                      hours_old=hours_old, description_format="markdown", verbose=0)
        if site == "linkedin":
            kwargs["linkedin_fetch_description"] = True
        if site in ("indeed", "glassdoor"):
            kwargs["country_indeed"] = location.lower()
        if site == "google":
            # jobspy replaces its own query (incl. the hours_old time filter) with google_search_term,
            # so the time phrase must be part of it, worded the way jobspy itself does.
            kwargs["google_search_term"] = f"{keyword} jobs near {location} visa sponsorship {google_time_phrase(hours_old)}"
        try:
            df = scrape_jobs(**kwargs)
        except Exception as exc:
            errors.append(f"{site}: {str(exc)[:200]}")
            continue
        for row in df.to_dict("records"):
            if listing := to_listing(row, site):
                listings.append(listing)
    return listings, errors
