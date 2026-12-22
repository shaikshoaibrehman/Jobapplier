"""Find the job boards of companies on the official UK / Netherlands visa-sponsor registers.

The registers list ~140k companies that are licensed to sponsor work visas. Tech-looking names are probed a few
dozen per cycle for a Greenhouse / Lever / Ashby / Personio board; boards that really belong to that company are
saved (AtsCompany origin "sponsor") and polled every cycle like other boards, so their jobs are auto-applied.
Names without a board are remembered and not retried for 60 days.
"""
from __future__ import annotations

import logging
import random
import re

import httpx

from src.sources import ats_discovery

log = logging.getLogger(__name__)

TECH = re.compile(r"\b(tech|technolog\w*|software|labs?|ai|data|digital|cloud|systems|analytics|solutions|platforms?|"
                  r"fintech|cyber\w*|robotics|computing|networks|saas|apps?|quantum|engineering|intelligence|"
                  r"informatics|automation|devices|semiconductors?|payments?|ventures)\b")
NOT_TECH = re.compile(r"\b(care|nursing|home ?care|restaurants?|cafe|catering|hotels?|school|college|academy|church|"
                      r"mosque|temple|construction|builders?|cleaning|takeaway|pharmacy|dental|clinic|salon|barbers?|"
                      r"farms?|transport|haulage|recruitment|staffing|security services|food|kitchen|bakery|"
                      r"butchers?|garage|motors?|taxis?|travel|tours|beauty|fashion|textiles?)\b")


def tech_names(index_names: dict[str, set[str]]) -> list[str]:
    """Tech-looking sponsor names (normalized), shuffled with a fixed seed so cycles walk through all of them."""
    names = {n for names in index_names.values() for n in names if TECH.search(n) and not NOT_TECH.search(n)}
    ordered = sorted(names)
    random.Random(42).shuffle(ordered)
    return ordered


class SponsorTargets:
    def __init__(self, index, per_cycle: int):
        self.index, self.per_cycle = index, per_cycle
        self._names: list[str] | None = None

    def due(self) -> list[str]:
        if self._names is None:
            self._names = tech_names(self.index.names)
        out = []
        for name in self._names:
            if ats_discovery._due(name):
                out.append(name)
                if len(out) >= self.per_cycle:
                    break
        return out

    async def run(self, client: httpx.AsyncClient) -> list[tuple[str, str, str]]:
        names = self.due() if self.per_cycle > 0 else []
        if not names:
            return []
        added = await ats_discovery.discover(client, {n: set() for n in names}, len(names), origin="sponsor")
        log.info("sponsor_targets: %d probed, %d boards found", len(names), len(added))
        return added
