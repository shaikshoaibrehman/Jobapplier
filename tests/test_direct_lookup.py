"""LinkedIn/Indeed job -> same job on the company's own portal -> applied there. No real network."""
import asyncio

import httpx
import pytest

from src import db
from src.applying import direct_lookup
from src.applying.direct_lookup import DirectLookup, same_title

pytestmark = pytest.mark.real_lookup

UUID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


def test_title_matching_is_strict():
    assert same_title("Backend Engineer (Python)", "Backend Engineer")
    assert same_title("Backend Engineer - Berlin", "Backend Engineer")
    assert same_title("Engineer, Backend", "Backend Engineer")
    assert not same_title("Senior Backend Engineer", "Backend Engineer")
    assert not same_title("Frontend Engineer", "Backend Engineer")


def _greenhouse(jobs):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io" and "/boards/acmerobotics/jobs" in request.url.path:
            return httpx.Response(200, json={"jobs": jobs})
        return httpx.Response(404)
    return handler


def _find(handler, company="Acme Robotics Ltd", title="Backend Engineer", country="DE", web=False):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await DirectLookup(web_search=web).find(client, company, title, country)
    return asyncio.run(run())


def test_finds_same_job_on_guessed_company_board(memdb):
    ref = _find(_greenhouse([
        {"id": 1, "title": "Senior Backend Engineer", "location": {"name": "Berlin, Germany"}},
        {"id": 2, "title": "Backend Engineer", "location": {"name": "London, UK"}},
        {"id": 3, "title": "Backend Engineer", "location": {"name": "Berlin, Germany"}},
    ]))
    assert ref == ("greenhouse", "acmerobotics", "3")
    assert db.AtsCompany.get(token="acmerobotics").origin == "discovered"  # polled from now on


def test_guessed_board_needs_matching_country(memdb):
    # Same name and title but no country on the posting: could be another "Acme Robotics" -> not used.
    assert _find(_greenhouse([{"id": 9, "title": "Backend Engineer", "location": {"name": ""}}])) is None


def test_web_search_finds_job_link(memdb):
    html = (f'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fjobs.lever.co%2Facme-robotics%2F{UUID}">'
            'Backend Engineer - Acme Robotics</a>')

    def handler(request):
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(200, text=html)
        return httpx.Response(404)

    assert _find(handler, web=True) == ("lever", "acme-robotics", UUID)


def test_linkedin_job_is_applied_on_portal(memdb, prof, answers, monkeypatch):
    from src.applying import orchestrator as apply_mod
    from src.applying.ats_appliers import ApplyResult
    from src.applying.resolver import Resolution
    from src.config import AppConfig
    from src.ats import AtsRef

    job = db.Job.create(source="linkedin", fingerprint="l", url="https://www.linkedin.com/jobs/view/1",
                        title="Backend Engineer", company="Acme Robotics", country_code="DE", relevance=0.9)

    async def fake_resolve(j):
        return Resolution("manual", "linkedin", j.url, reason="linkedin (auto-apply not supported)")

    async def fake_find(self, client, company, title, country):
        return AtsRef("greenhouse", "acmerobotics", "3")

    async def fake_prepare(j, tailor, pdf):
        return db.ResumeVersion.create(job=j, docx_path="r.docx")

    opened = []

    async def fake_browser(ats, url, answerer, resume, **kw):
        opened.append((ats, url))
        return ApplyResult("submitted", confirmation="ok")

    class Notifier:
        async def applied(self, *a, **k):
            pass

    monkeypatch.setattr(apply_mod, "resolve", fake_resolve)
    monkeypatch.setattr(direct_lookup.DirectLookup, "find", fake_find)
    monkeypatch.setattr(apply_mod, "prepare_resume", fake_prepare)
    monkeypatch.setattr(apply_mod, "apply_in_browser", fake_browser)
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, Notifier())
    assert asyncio.run(orch.process(job)) == "submitted"
    assert opened[0][0] == "greenhouse" and "for=acmerobotics&token=3" in opened[0][1]
    saved = db.Job.get_by_id(job.id)
    assert saved.status == "applied" and saved.ats_type == "greenhouse" and saved.source == "linkedin"


def test_guessed_board_without_job_country_is_not_used(memdb):
    jobs = [{"id": 5, "title": "Backend Engineer", "location": {"name": "Berlin, Germany"}}]
    assert _find(_greenhouse(jobs), country=None) is None


def test_search_result_title_formats():
    from src.applying.direct_lookup import result_mentions_title

    for text in ("Backend Engineer at Acme Robotics", "Acme Robotics: Backend Engineer",
                 "Backend Engineer - Acme Robotics | Lever", "Backend Engineer @ Acme"):
        assert result_mentions_title(text, "Backend Engineer"), text
    assert result_mentions_title("Back-end Engineer at Acme", "Back-end Engineer")
    assert not result_mentions_title("Senior Backend Engineer at Acme", "Backend Engineer")


def test_web_search_accepts_at_company_format(memdb):
    html = (f'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fjobs.lever.co%2Facme-robotics%2F{UUID}">'
            'Backend Engineer at Acme Robotics</a>')

    def handler(request):
        return httpx.Response(200, text=html) if request.url.host == "html.duckduckgo.com" else httpx.Response(404)

    assert _find(handler, web=True) == ("lever", "acme-robotics", UUID)
