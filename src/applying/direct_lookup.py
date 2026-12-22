"""Find a LinkedIn/Indeed/Glassdoor job on the company's own careers portal, so it can be applied to there.

1. The company's Greenhouse/Lever/Ashby/SmartRecruiters/Workable board (known, or found by trying likely
   board names) is searched for the same job title (and country, when known).
2. Otherwise a web search for "<company> <title>" looks for a link to that job on a supported portal.
Only an exact or near-exact title match is accepted, so the agent never applies to a different job.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from src import db
from src.ats import AUTO_ATS, AtsRef, detect_ats
from src.filtering.location import detect_country
from src.outreach.domains import SearchBlocked, matches_company
from src.sources import ats_boards
from src.sources.ats_discovery import slug_candidates

log = logging.getLogger(__name__)

BOARD_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio")
_SENIORITY = {"senior", "sr", "junior", "jr", "lead", "staff", "principal", "ii", "iii", "i", "iv"}


def norm_title(title: str) -> str:
    title = re.sub(r"\(.*?\)|\[.*?\]", " ", title.lower())
    title = re.split(r"\s[-–|@]\s", title)[0]  # "Backend Engineer - Berlin" -> "backend engineer"
    return " ".join(re.findall(r"[a-z0-9+#]+", title))


def same_title(a: str, b: str) -> bool:
    """Exact after normalising, or same words ignoring order; seniority words must agree."""
    na, nb = norm_title(a), norm_title(b)
    if na == nb:
        return True
    wa, wb = set(na.split()), set(nb.split())
    if (wa & _SENIORITY) != (wb & _SENIORITY):
        return False  # "Senior Backend Engineer" is a different job from "Backend Engineer"
    return bool(wa) and len(wa & wb) / len(wa | wb) >= 0.85


_RESULT_PARTS = re.compile(r"\s+(?:at|@)\s+|:\s+|\s+[-–|]\s+", re.I)


def result_mentions_title(text: str, title: str) -> bool:
    """Search result titles wrap the job title: 'Backend Engineer at Acme', 'Acme: Backend Engineer',
    'Backend Engineer - Acme | Lever'. Any part matching the title counts ('Back-end' is not split)."""
    return any(same_title(part, title) for part in _RESULT_PARTS.split(text or "") if part.strip())


class DirectLookup:
    def __init__(self, web_search: bool = True, max_web_searches: int = 10):
        self.web_search, self.web_left = web_search, max_web_searches
        self._boards: dict[tuple[str, str, str], list] = {}  # (ats, token, title) -> postings; per apply cycle

    async def _board(self, client: httpx.AsyncClient, ats: str, token: str, title: str) -> list:
        """Postings on that board with the same title. Filtering inside the fetcher keeps it cheap
        (SmartRecruiters otherwise fetches details for every posting)."""
        key = (ats, token, norm_title(title))
        if key not in self._boards:
            try:
                self._boards[key] = await ats_boards.FETCHERS[ats](client, token,
                                                                   lambda t, d="": same_title(t, title))
            except (ats_boards.NotFound, httpx.HTTPError, ValueError, KeyError, TypeError):
                self._boards[key] = []
        return self._boards[key]

    def _pick(self, listings: list, title: str, country: str | None, strict: bool):
        """strict (a board only guessed from the company name): the country must match too, so a different
        company that happens to use the same board name is never applied to."""
        if strict and not country:
            return None  # a guessed board with no country to cross-check could belong to another company
        matches = [j for j in listings if same_title(j.title, title)]
        if country:
            allowed = (country,) if strict else (country, None)
            matches = [j for j in matches if (j.country_code or detect_country(j.location)) in allowed]
        return matches[0] if matches else None

    async def find(self, client: httpx.AsyncClient, company: str, title: str, country: str | None) -> AtsRef | None:
        # 1) boards we already know, or that exist under a likely name for this company
        slugs = slug_candidates(company)
        known = [(c.ats, c.token) for c in db.AtsCompany.select().where(db.AtsCompany.token.in_(slugs))]
        candidates = known + [(ats, s) for s in slugs for ats in BOARD_ATS if (ats, s) not in known]
        for ats, token in candidates:
            listings = await self._board(client, ats, token, title)
            if match := self._pick(listings, title, country, strict=(ats, token) not in known):
                db.AtsCompany.insert(ats=ats, token=token, origin="discovered").on_conflict_ignore().execute()
                return AtsRef(ats, token, match.ats_job_id)
        # 2) web search for a link to this job on a supported portal
        return await self._search(client, company, title)

    async def _search(self, client: httpx.AsyncClient, company: str, title: str) -> AtsRef | None:
        if not self.web_search or self.web_left <= 0 or _search_cooling():
            return None
        self.web_left -= 1
        try:
            resp = await client.post("https://html.duckduckgo.com/html/", data={"q": f"{company} {title} apply"})
            if resp.status_code in (202, 403, 429) or "anomaly" in resp.text[:5000].lower():
                raise SearchBlocked(f"DuckDuckGo returned {resp.status_code}")
        except SearchBlocked as exc:
            db.set_setting("cooldown:duckduckgo", (db.utcnow() + dt.timedelta(hours=3)).isoformat())
            log.warning("Web search blocked (%s); pausing it for 3h", exc)
            return None
        except httpx.HTTPError:
            return None
        for a in BeautifulSoup(resp.text, "html.parser").select("a.result__a"):
            href = a.get("href", "")
            if "uddg=" in href:
                href = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            ref = detect_ats(href)
            if not (ref and ref.ats in AUTO_ATS and ref.token and ref.job_id):
                continue
            if matches_company(ref.token, company) and result_mentions_title(a.get_text(" "), title):
                db.AtsCompany.insert(ats=ref.ats, token=ref.token, origin="discovered").on_conflict_ignore().execute()
                return ref
        return None


def _search_cooling() -> bool:
    until = db.get_setting("cooldown:duckduckgo")
    return bool(until) and dt.datetime.fromisoformat(until) > db.utcnow()
