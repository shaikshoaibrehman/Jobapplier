"""Hacker News 'Who is hiring?' with VISA tag. No network."""
import asyncio

import httpx

from src import db
from src.sources import hn_hiring

POSTS = [
    {"id": 1, "text": "Acme AI | Senior Python Engineer | Berlin, Germany | VISA | Full-time<p>We sponsor visas. "
                      "Apply: https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme&#x2F;0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"},
    {"id": 2, "text": "Beta | Backend Developer (Python) | Remote (EU) | Relocation offered<p>Email jobs@beta.io"},
    {"id": 3, "text": "Gamma | Python Engineer | NYC | ONSITE<p>US citizens only, no visa sponsorship"},
    {"id": 4, "text": "Delta | Sales Manager | London | VISA"},
]


def _handler(request):
    if "search_by_date" in str(request.url):
        return httpx.Response(200, json={"hits": [{"objectID": "99", "title": "Ask HN: Who is hiring? (December 2026)"}]})
    return httpx.Response(200, json={"children": POSTS})


def _run():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            return await hn_hiring.fetch(client, [], lambda t, d="": "python" in t.lower() or "engineer" in t.lower())
    return asyncio.run(go())


def test_visa_posts_parsed(memdb):
    jobs = _run()
    by_company = {j.company: j for j in jobs}
    assert set(by_company) == {"Acme AI", "Beta"}  # no-visa and sales posts dropped
    assert by_company["Acme AI"].apply_url.startswith("https://jobs.lever.co/acme/")
    assert "send your CV to jobs@beta.io" in by_company["Beta"].description and by_company["Beta"].remote


def test_runs_once_a_day(memdb):
    assert _run()
    assert _run() == []
    db.Setting.delete().execute()
    assert _run()
