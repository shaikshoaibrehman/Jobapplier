"""Official / public job APIs: MyCareersFuture (Singapore government), EURES (EU job mobility portal) and the
Bundesagentur für Arbeit (German federal employment agency).

Each hardcodes its own geography. Endpoints and field names are read tolerantly; if an API changes or refuses us,
the source logs a warning and returns nothing for that cycle (it never stops the search).
"""
from __future__ import annotations

import logging

import httpx

from src.models import JobListing
from src.utils import from_iso, html_to_text

log = logging.getLogger(__name__)

MCF_URL = "https://api.mycareersfuture.gov.sg/v2/jobs"
BA_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobs"
BA_API_KEY = "jobboerse-jobsuche"  # public client key documented at jobsuche.api.bund.dev
EURES_URL = "https://europa.eu/eures/eures-apps/searchengine/page/jv-search/search"
EURES_COUNTRIES = {"DE": "Germany", "NL": "Netherlands", "FR": "France", "BE": "Belgium", "ES": "Spain",
                   "IE": "Ireland", "PT": "Portugal", "AT": "Austria", "LU": "Luxembourg", "SE": "Sweden",
                   "DK": "Denmark", "FI": "Finland", "PL": "Poland", "CZ": "Czechia", "IT": "Italy",
                   "EE": "Estonia", "LT": "Lithuania", "MT": "Malta", "CY": "Cyprus"}


def _get(d, *path, default=None):
    for key in path:
        if not isinstance(d, dict):
            return default
        d = d.get(key)
    return default if d is None else d


async def mycareersfuture(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out, seen = [], set()
    for kw in keywords[:4]:
        try:
            resp = await client.get(MCF_URL, params={"search": kw, "limit": 100, "page": 0}, timeout=30)
            resp.raise_for_status()
            results = resp.json().get("results") or []
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("MyCareersFuture unavailable: %s", exc)
            return out
        for j in results:
            uuid, title = j.get("uuid"), (j.get("title") or "").strip()
            desc = html_to_text(j.get("description") or "")
            if not uuid or uuid in seen or not title or not title_ok(title, desc):
                continue
            seen.add(uuid)
            url = _get(j, "metadata", "jobDetailsUrl") or f"https://www.mycareersfuture.gov.sg/job/{uuid}"
            out.append(JobListing(
                source="mycareersfuture", external_id=uuid, url=url, apply_url=url, title=title,
                company=_get(j, "postedCompany", "name", default="Unknown"), location="Singapore",
                country_code="SG", description=desc,
                posted_at=from_iso(_get(j, "metadata", "newPostingDate") or _get(j, "metadata", "createdAt"))))
    log.info("mycareersfuture: %d relevant", len(out))
    return out


async def bundesagentur(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out, seen = [], set()
    for kw in keywords[:4]:
        try:
            resp = await client.get(BA_URL, headers={"X-API-Key": BA_API_KEY}, timeout=30, params={
                "was": kw, "wo": "Deutschland", "umkreis": 200, "angebotsart": 1, "size": 100, "page": 1})
            resp.raise_for_status()
            offers = resp.json().get("stellenangebote") or []
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Bundesagentur jobsuche unavailable (skipped this cycle): %s", exc)
            return out
        for j in offers:
            ref, title = j.get("refnr"), (j.get("titel") or j.get("beruf") or "").strip()
            if not ref or ref in seen or not title or not title_ok(title, ""):
                continue
            seen.add(ref)
            city = _get(j, "arbeitsort", "ort", default="")
            url = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{ref}"
            out.append(JobListing(
                source="bundesagentur", external_id=ref, url=url, apply_url=j.get("externeUrl") or url, title=title,
                company=j.get("arbeitgeber") or "Unknown", location=f"{city}, Germany" if city else "Germany",
                country_code="DE", description="",
                posted_at=from_iso(j.get("aktuelleVeroeffentlichungsdatum") or j.get("modifikationsTimestamp"))))
    log.info("bundesagentur: %d relevant", len(out))
    return out


async def eures(client: httpx.AsyncClient, keywords: list[str], title_ok) -> list[JobListing]:
    out, seen = [], set()
    for kw in keywords[:3]:
        body = {"resultsPerPage": 50, "page": 1, "sortSearch": "MOST_RECENT", "publicationPeriod": "LAST_WEEK",
                "keywords": [{"keyword": kw, "specificSearchCode": "EVERYWHERE"}],
                "locationCodes": [c.lower() for c in EURES_COUNTRIES], "requiredLanguages": [{"isoCode": "en"}]}
        try:
            resp = await client.post(EURES_URL, json=body, timeout=30)
            resp.raise_for_status()
            jvs = resp.json().get("jvs") or []
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("EURES unavailable (skipped this cycle): %s", exc)
            return out
        for j in jvs:
            jid, title = j.get("id"), (j.get("title") or "").strip()
            desc = html_to_text(j.get("description") or "")
            if not jid or jid in seen or not title or not title_ok(title, desc):
                continue
            seen.add(jid)
            codes = [c.upper() for c in (j.get("locationMap") or {})]
            code = next((c for c in codes if c in EURES_COUNTRIES), None)
            url = f"https://europa.eu/eures/portal/jv-se/jv-details/{jid}?lang=en"
            out.append(JobListing(
                source="eures", external_id=jid, url=url, apply_url=url, title=title,
                company=_get(j, "employer", "name", default="Unknown"),
                location=EURES_COUNTRIES.get(code, "Europe"), country_code=code, description=desc,
                posted_at=from_iso(j.get("creationDate"))))
    log.info("eures: %d relevant", len(out))
    return out


BOARDS = {"mycareersfuture": mycareersfuture, "bundesagentur": bundesagentur, "eures": eures}
