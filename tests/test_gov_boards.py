"""MyCareersFuture, Bundesagentur, EURES: field mapping, title filter, failures never crash. No network."""
import asyncio

import httpx

from src.sources import boards, gov_boards

OK = lambda t, d="": "python" in t.lower()  # noqa: E731


def _run(fetcher, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetcher(client, ["Python Developer"], OK)
    return asyncio.run(go())


def test_mycareersfuture_mapping():
    data = {"results": [
        {"uuid": "u1", "title": "Python Developer", "description": "<p>FastAPI</p>",
         "postedCompany": {"name": "Acme Pte Ltd"}, "metadata": {"jobDetailsUrl": "https://mcf/job/u1",
                                                                  "newPostingDate": "2026-12-20"}},
        {"uuid": "u2", "title": "Accountant", "postedCompany": {"name": "B"}}]}
    jobs = _run(gov_boards.mycareersfuture, lambda r: httpx.Response(200, json=data))
    assert [(j.title, j.company, j.country_code, j.url) for j in jobs] == [
        ("Python Developer", "Acme Pte Ltd", "SG", "https://mcf/job/u1")]


def test_bundesagentur_mapping_and_api_key():
    seen = []

    def handler(request):
        seen.append(request.headers.get("X-API-Key"))
        return httpx.Response(200, json={"stellenangebote": [
            {"refnr": "10000-1", "titel": "Python Developer (m/w/d)", "arbeitgeber": "Acme GmbH",
             "arbeitsort": {"ort": "Berlin"}, "aktuelleVeroeffentlichungsdatum": "2026-12-19"}]})

    jobs = _run(gov_boards.bundesagentur, handler)
    assert seen[0] == gov_boards.BA_API_KEY
    assert jobs[0].location == "Berlin, Germany" and jobs[0].country_code == "DE" and jobs[0].company == "Acme GmbH"
    assert jobs[0].url.endswith("/jobdetail/10000-1")


def test_eures_mapping():
    data = {"jvs": [{"id": "abc", "title": "Senior Python Developer", "description": "Django",
                     "employer": {"name": "NL Corp"}, "locationMap": {"nl": ["Amsterdam"]}}]}
    jobs = _run(gov_boards.eures, lambda r: httpx.Response(200, json=data))
    assert (jobs[0].country_code, jobs[0].location, jobs[0].company) == ("NL", "Netherlands", "NL Corp")


def test_failures_return_empty_never_raise():
    for fetcher in (gov_boards.mycareersfuture, gov_boards.bundesagentur, gov_boards.eures):
        assert _run(fetcher, lambda r: httpx.Response(403)) == []
        assert _run(fetcher, lambda r: httpx.Response(200, text="not json")) == []


def test_registered():
    for name in ("mycareersfuture", "bundesagentur", "eures"):
        assert name in boards.BOARDS
