"""Changes agreed with the second reviewer: visa_note, SMTP port fallback, per-domain email cap, Ashby fallback."""
import asyncio
import smtplib
from pathlib import Path
from types import SimpleNamespace

import httpx

from src import db
from src.applying import email_apply
from src.applying import orchestrator as apply_mod
from src.applying.question_answerer import Answerer
from src.applying.resolver import Resolution
from src.config import AppConfig, Secrets
from src.sources import ats_boards

NOTE = "I am an Indian national and will require visa sponsorship."


def test_visa_note_used_for_free_text_only(prof, answers):
    prof.visa_note = NOTE
    a = Answerer(prof, answers, None, False)
    assert asyncio.run(a.answer("Please describe your work authorization status", "long text")) == NOTE
    assert asyncio.run(a.answer("Will you require visa sponsorship?", "single choice", ["Yes", "No"])) == "Yes"


def test_email_footer_has_visa_note(prof):
    prof.visa_note = NOTE

    class NoLLM:
        async def json(self, *a, **k):
            raise email_apply.LLMError("offline")

    job = SimpleNamespace(title="Backend Engineer", company="Acme", location_raw="Dubai")
    _, body = asyncio.run(email_apply.compose(NoLLM(), prof, job, "3+ years", []))
    assert NOTE in body and body.index(NOTE) < body.index("Kind regards")


def test_smtp_falls_back_to_other_port(monkeypatch, tmp_path):
    tried = []

    def fake(secrets, msg, port):
        tried.append(port)
        if port == 587:
            raise OSError("blocked")

    monkeypatch.setattr(email_apply, "_smtp_send", fake)
    att = tmp_path / "r.docx"
    att.write_bytes(b"x")
    s = Secrets(gmail_address="me@gmail.com", gmail_app_password="pw", gmail_smtp_port=587)
    assert email_apply._send(s, "hr@acme.com", "s", "b", att)
    assert tried == [587, 465]

    def auth_fail(secrets, msg, port):
        tried.append(port)
        raise smtplib.SMTPAuthenticationError(535, b"bad")

    tried.clear()
    monkeypatch.setattr(email_apply, "_smtp_send", auth_fail)
    try:
        email_apply._send(s, "hr@acme.com", "s", "b", att)
        raise AssertionError("expected auth error")
    except smtplib.SMTPAuthenticationError:
        assert tried == [587]  # wrong password must not be retried on another port


def test_domain_cap_defers(memdb, prof, answers, monkeypatch, tmp_path):
    cfg = AppConfig.model_validate({"apply": {"email_max_per_domain_per_day": 1}})
    job = db.Job.create(source="x", fingerprint="f", url="u", title="Backend Engineer", company="Acme")
    other = db.Job.create(source="x", fingerprint="g", url="v", title="Data Engineer", company="Acme")
    db.Application.create(job=other, method="email", status="submitted", company="Acme", to_email="hr@acme.com")
    resume = db.ResumeVersion.create(job=job, docx_path=str(tmp_path / "r.docx"))
    orch = apply_mod.ApplyOrchestrator(cfg, prof, answers, None, None, None)
    out = asyncio.run(orch._apply_email(job, resume, Resolution("email", email="careers@acme.com"), False))
    assert out.startswith("deferred") and db.Job.get_by_id(job.id).status == "deferred"
    db.Job.update(updated_at=db.day_start().replace(year=2000)).where(db.Job.id == job.id).execute()
    orch.cfg.apply.enabled = False
    asyncio.run(orch.run_cycle(job_ids=[999]))  # requeue happens at the start of every cycle
    assert db.Job.get_by_id(job.id).status == "queued"


def test_ashby_falls_back_to_board_page():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(500)
        assert request.url.params["organizationId"] == "acme"
        return httpx.Response(200, json={"jobPostings": [
            {"id": "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b", "title": "Backend Engineer", "locationName": "London"},
            {"id": "x", "title": "Sales Lead"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ats_boards.ashby(client, "acme", lambda t, d="": "Engineer" in t)

    jobs = asyncio.run(run())
    assert len(jobs) == 1 and jobs[0].url.endswith("0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b") and jobs[0].location == "London"


__all__ = ["Path"]
