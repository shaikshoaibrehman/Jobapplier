"""Find the company's own ATS job board for companies seen on LinkedIn/Indeed/etc.

LinkedIn/Indeed jobs can't be auto-applied, but most tech employers post the same jobs on a public
Greenhouse/Lever/Ashby board, which can. For each new company we try a few likely board slugs and only accept
a board when it provably belongs to that company (board name matches, or it lists the same job title).
Accepted boards are polled every cycle from then on, so coverage keeps growing on its own.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re

import httpx

from src import db
from src.filtering.sponsor_registers import normalize_company

log = logging.getLogger(__name__)

PROBE_ATS = ("greenhouse", "lever", "ashby", "personio")
RETRY_MISSES_AFTER_DAYS = 60


def slug_candidates(company: str) -> list[str]:
    tokens = normalize_company(company).split()
    if not tokens:
        return []
    candidates = ["".join(tokens), "-".join(tokens)]
    if len(tokens) > 1 and len(tokens[0]) >= 4:
        candidates.append(tokens[0])
    return [c for c in dict.fromkeys(candidates) if len(c) >= 3]


def _norm_title(title: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", re.sub(r"\(.*?\)", " ", title.lower())).split())


async def _board(client: httpx.AsyncClient, ats: str, slug: str) -> tuple[list[str], str | None] | None:
    """Return (job titles, board display name) or None if there is no such board."""
    try:
        if ats == "greenhouse":
            resp = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
            if resp.status_code != 200:
                return None
            titles = [j.get("title", "") for j in resp.json().get("jobs", [])]
            meta = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
            return titles, (meta.json().get("name") if meta.status_code == 200 else None)
        if ats == "lever":
            resp = await client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
            if resp.status_code != 200 or not isinstance(resp.json(), list):
                return None
            return [j.get("text", "") for j in resp.json()], None
        if ats == "personio":
            from src.sources import ats_boards

            jobs = await ats_boards.personio(client, slug, lambda t, d="": True)
            return [j.title for j in jobs], (jobs[0].company if jobs else None)
        resp = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        if resp.status_code != 200:
            return None
        return [j.get("title", "") for j in resp.json().get("jobs", [])], None
    except Exception:  # missing board, bad JSON/XML, network: treat as "no board"
        return None


def belongs_to(company: str, seen_titles: set[str], board_titles: list[str], board_name: str | None) -> bool:
    if board_name and normalize_company(board_name) == normalize_company(company):
        return True
    wanted = {_norm_title(t) for t in seen_titles}
    return any(_norm_title(t) in wanted for t in board_titles)


def _due(company: str) -> bool:
    last = db.get_setting(f"probed:{normalize_company(company)}")
    if not last:
        return True
    when = dt.datetime.fromisoformat(last.split("|")[0])
    return last.endswith("|none") and db.utcnow() - when > dt.timedelta(days=RETRY_MISSES_AFTER_DAYS)


def _exact_slug(company: str, slug: str, titles: set[str]) -> bool:
    """No job titles to compare (sponsor-register names): accept only a long, exact name slug."""
    return not titles and slug == "".join(normalize_company(company).split()) and len(slug) >= 8


async def _probe(client: httpx.AsyncClient, company: str, titles: set[str], sem: asyncio.Semaphore):
    async with sem:
        for slug in slug_candidates(company):
            for ats in PROBE_ATS:
                board = await _board(client, ats, slug)
                if board and board[0] and (belongs_to(company, titles, *board)
                                           or (board[1] is None and _exact_slug(company, slug, titles))):
                    return ats, slug
        return None


async def discover(client: httpx.AsyncClient, companies: dict[str, set[str]], limit: int,
                   origin: str = "discovered") -> list[tuple[str, str, str]]:
    """companies: {company name: job titles seen}. Returns newly added (ats, slug, company)."""
    todo = [(c, t) for c, t in companies.items() if normalize_company(c) and _due(c)][:limit]
    if not todo:
        return []
    sem = asyncio.Semaphore(6)
    results = await asyncio.gather(*(_probe(client, c, t, sem) for c, t in todo))
    added = []
    for (company, _), found in zip(todo, results):
        key = f"probed:{normalize_company(company)}"
        if found:
            ats, slug = found
            inserted = db.AtsCompany.insert(ats=ats, token=slug, origin=origin).on_conflict_ignore().execute()
            db.set_setting(key, f"{db.utcnow().isoformat()}|{ats}:{slug}")
            if inserted:
                added.append((ats, slug, company))
        else:
            db.set_setting(key, f"{db.utcnow().isoformat()}|none")
    if added:
        log.info("ATS discovery: %d new company boards: %s", len(added), ", ".join(f"{c} ({a})" for a, _, c in added))
    return added
