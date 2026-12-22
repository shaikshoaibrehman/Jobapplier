"""Sponsor-register companies -> their own job boards. No network."""
import asyncio

import httpx

from src import db
from src.sources import ats_discovery, sponsor_targets


def test_tech_name_filter():
    names = {"GB": {"acme software", "sunrise care homes", "quantum data labs", "bobs takeaway", "north digital"}}
    picked = set(sponsor_targets.tech_names(names))
    assert picked == {"acme software", "quantum data labs", "north digital"}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_sponsor_board_found_and_saved(memdb):
    def handler(request):
        if request.url.host == "boards-api.greenhouse.io" and "/boards/acmesoftware/jobs" in request.url.path:
            return httpx.Response(200, json={"jobs": [{"title": "Backend Engineer"}]})
        if request.url.host == "boards-api.greenhouse.io" and request.url.path.endswith("/boards/acmesoftware"):
            return httpx.Response(200, json={"name": "Acme Software"})
        return httpx.Response(404)

    class Index:
        names = {"GB": {"acme software", "zeta care homes"}}

    async def run():
        async with _client(handler) as client:
            return await sponsor_targets.SponsorTargets(Index(), 10).run(client)

    added = asyncio.run(run())
    assert added == [("greenhouse", "acmesoftware", "acme software")]
    assert db.AtsCompany.get(token="acmesoftware").origin == "sponsor"
    assert not ats_discovery._due("acme software")  # not probed again


def test_wrong_company_board_rejected_and_miss_remembered(memdb):
    def handler(request):
        if "/boards/acmesoftware/jobs" in request.url.path:
            return httpx.Response(200, json={"jobs": [{"title": "Sales"}]})
        if request.url.path.endswith("/boards/acmesoftware"):
            return httpx.Response(200, json={"name": "Totally Different Ltd"})
        return httpx.Response(404)

    class Index:
        names = {"GB": {"acme software"}}

    async def run():
        async with _client(handler) as client:
            return await sponsor_targets.SponsorTargets(Index(), 10).run(client)

    assert asyncio.run(run()) == [] and not db.AtsCompany.select().exists()
    assert db.get_setting("probed:acme software").endswith("|none")


def test_exact_long_slug_accepted_without_titles():
    assert ats_discovery._exact_slug("Quantum Data Labs", "quantumdatalabs", set())
    assert not ats_discovery._exact_slug("Ab Co", "ab", set())
