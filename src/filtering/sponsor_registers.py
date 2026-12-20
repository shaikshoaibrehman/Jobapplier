"""Official government lists of companies licensed to sponsor work visas (UK, Netherlands)."""
from __future__ import annotations

import csv
import io
import logging
import re
import time
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from src.utils import USER_AGENT

log = logging.getLogger(__name__)

UK_PAGE = "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
NL_PAGE = "https://ind.nl/en/public-register-recognised-sponsors/public-register-regular-labour-and-highly-skilled-migrants"

_SUFFIXES = {
    "ltd", "limited", "plc", "llp", "llc", "inc", "incorporated", "corp", "corporation", "co", "company", "bv",
    "nv", "gmbh", "ag", "sa", "sas", "sarl", "srl", "spa", "pty", "pte", "group", "holdings", "holding",
    "international", "technologies", "technology", "uk", "europe", "the", "t/a",
}


def normalize_company(name: str) -> str:
    tokens = re.sub(r"[^a-z0-9 ]+", " ", name.lower().replace("b.v.", "bv").replace("n.v.", "nv")).split()
    while tokens and tokens[-1] in _SUFFIXES:
        tokens.pop()
    while tokens and tokens[0] == "the":
        tokens.pop(0)
    return " ".join(tokens)


class SponsorIndex:
    def __init__(self, directory: Path):
        self.directory = directory
        self.names: dict[str, set[str]] = {}

    def load(self) -> None:
        for code in ("GB", "NL"):
            path = self.directory / f"{code}.txt"
            if path.exists():
                self.names[code] = set(path.read_text(encoding="utf-8").splitlines())
        log.info("Sponsor registers loaded: %s", {k: len(v) for k, v in self.names.items()})

    def lookup(self, company: str) -> set[str]:
        key = normalize_company(company)
        if not key:
            return set()
        return {code for code, names in self.names.items() if key in names}

    def stale(self, refresh_days: int) -> bool:
        files = [self.directory / f"{c}.txt" for c in ("GB", "NL")]
        return any(not f.exists() or time.time() - f.stat().st_mtime > refresh_days * 86400 for f in files)

    async def refresh(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=120, follow_redirects=True) as client:
            for code, fetcher in (("GB", self._fetch_uk), ("NL", self._fetch_nl)):
                try:
                    names = await fetcher(client)
                    if names:
                        (self.directory / f"{code}.txt").write_text("\n".join(sorted(names)), encoding="utf-8")
                        log.info("Sponsor register %s refreshed: %d companies", code, len(names))
                except Exception as exc:  # network/format changes must not break the agent
                    log.warning("Sponsor register %s refresh failed: %s", code, exc)
        self.load()

    @staticmethod
    async def _fetch_uk(client: httpx.AsyncClient) -> set[str]:
        page = await client.get(UK_PAGE)
        page.raise_for_status()
        link = next((a["href"] for a in BeautifulSoup(page.text, "html.parser").find_all("a", href=True)
                     if a["href"].lower().endswith(".csv")), None)
        if not link:
            raise ValueError("CSV link not found on gov.uk page")
        resp = await client.get(link)
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig", errors="replace")))
        return {n for row in reader if (n := normalize_company(row.get("Organisation Name", "")))}

    @staticmethod
    async def _fetch_nl(client: httpx.AsyncClient) -> set[str]:
        page = await client.get(NL_PAGE)
        page.raise_for_status()
        soup = BeautifulSoup(page.text, "html.parser")
        names = set()
        for row in soup.select("table tr"):
            cell = row.find("td")
            if cell and (n := normalize_company(cell.get_text(" ", strip=True))):
                names.add(n)
        return names
