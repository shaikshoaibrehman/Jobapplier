"""Regression tests for review round 2 (resolver embeds, ATS reactivation, job_ids status guard, dry_run plumbing)."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import httpx

from src import db
from src.applying import orchestrator as apply_mod
from src.applying.resolver import resolve
from src.config import AppConfig
from src.sources.orchestrator import reactivate_companies

UUID_A = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
UUID_B = "1f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"


def _job(url):
    return SimpleNamespace(ats_type=None, ats_token=None, ats_job_id=None, apply_url=None, url=url,
                           description="", apply_email=None, final_url=None)


def _resolve_with_page(html: str):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, html=html))

    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await resolve(_job("https://acme.com/careers/backend"), client)

    return asyncio.run(run())


def test_single_embedded_job_link_is_used_even_if_repeated():
    link = f"https://jobs.lever.co/acme/{UUID_A}/apply"
    r = _resolve_with_page(f'<a href="{link}">Apply</a> <a href="{link}">Apply now</a>')
    assert r.method == "ats" and UUID_A in r.url


def test_multiple_embedded_jobs_are_not_guessed():
    r = _resolve_with_page(f'<a href="https://jobs.lever.co/acme/{UUID_A}">A</a>'
                           f'<a href="https://jobs.lever.co/acme/{UUID_B}">B</a>')
    assert r.method == "manual"


def test_disabled_companies_reactivated_after_a_week(memdb):
    old = db.utcnow() - dt.timedelta(days=8)
    db.AtsCompany.create(ats="lever", token="old", active=False, failures=3, last_polled=old)
    db.AtsCompany.create(ats="lever", token="recent", active=False, failures=3, last_polled=db.utcnow())
    assert reactivate_companies() == 1
    assert db.AtsCompany.get(db.AtsCompany.token == "old").active
    assert not db.AtsCompany.get(db.AtsCompany.token == "recent").active


def test_explicit_job_ids_never_reapply(memdb, prof, answers, monkeypatch):
    applied = db.Job.create(source="x", fingerprint="a", url="u1", title="T", company="A", status="applied")
    failed = db.Job.create(source="x", fingerprint="b", url="u2", title="T", company="B", status="failed")
    processed = []

    async def fake_process(self, job, dry_run=False, capped=False, **kw):
        processed.append(job.id)
        return "ok"

    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "process", fake_process)
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    asyncio.run(orch.run_cycle(job_ids=[applied.id, failed.id]))
    assert processed == [failed.id]


def test_manual_dry_run_is_an_argument(memdb, prof, answers):
    job = db.Job.create(source="x", fingerprint="c", url="u3", title="T", company="C", status="applying")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert not hasattr(orch, "_dry_run")
    out = asyncio.run(orch._manual(job, None, "why", None, dry_run=True))
    assert out.startswith("dry_run") and db.Job.get_by_id(job.id).status == "queued"
    assert db.Application.select().count() == 0
