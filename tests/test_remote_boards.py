"""Remote-from-India boards: eligibility, parsing, evaluation without visa. No network."""
import asyncio

import httpx

from src.config import AppConfig, visa_patterns
from src.filtering.evaluate import evaluate
from src.filtering.visa import VisaDetector
from src.sources import remote_boards

OK = lambda t, d="": "python" in t.lower()  # noqa: E731


def _run(fetcher, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetcher(client, [], OK)
    return asyncio.run(go())


def test_eligibility():
    assert remote_boards.eligible([]) and remote_boards.eligible(["Worldwide"]) and remote_boards.eligible("APAC")
    assert not remote_boards.eligible(["United States"]) and not remote_boards.eligible("USA Only")


def test_himalayas():
    data = {"jobs": [
        {"title": "Python Developer", "companyName": "Acme", "applicationLink": "https://acme.com/a",
         "description": "<p>FastAPI</p>", "locationRestrictions": []},
        {"title": "Python Engineer", "companyName": "US Co", "applicationLink": "https://us.co/b",
         "locationRestrictions": ["United States"]}]}
    jobs = _run(remote_boards.himalayas, lambda r: httpx.Response(200, json=data))
    assert [j.company for j in jobs] == ["Acme"]
    assert all(j.remote and j.source == "himalayas" for j in jobs)


def test_weworkremotely_rss():
    rss = """<rss><channel><item><title>Acme: Senior Python Engineer</title><link>https://wwr/1</link>
    <region>Anywhere in the World</region><description>Django</description></item>
    <item><title>Beta: Python Dev</title><link>https://wwr/2</link><region>USA Only</region></item></channel></rss>"""
    jobs = _run(remote_boards.weworkremotely, lambda r: httpx.Response(200, text=rss))
    assert {(j.company, j.title) for j in jobs} == {("Acme", "Senior Python Engineer")}


def test_workingnomads():
    data = [{"url": "https://wn/1", "title": "Python Backend Engineer", "company_name": "Gamma", "location": "Anywhere"},
            {"url": "https://wn/2", "title": "Python Dev", "company_name": "Delta", "location": "Germany only"}]
    jobs = _run(remote_boards.workingnomads, lambda r: httpx.Response(200, json=data))
    assert [j.company for j in jobs] == ["Gamma"]


def test_remote_board_job_passes_without_visa(prof):
    from src.models import JobListing

    cfg = AppConfig.model_validate({"search": {"keywords": ["Python Developer"]}})
    job = JobListing(source="himalayas", url="u", title="Python Developer", company="Acme",
                     location="Remote (Worldwide)", remote=True, description="Python FastAPI Django APIs")
    ev = evaluate(job, cfg, prof, VisaDetector(visa_patterns()))
    assert ev.status == "queued", ev.reason
