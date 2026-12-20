import asyncio
from pathlib import Path

import pytest

from src.applying import orchestrator as apply_mod
from src.applying.ats_appliers import GreenhouseApplier
from src.applying.question_answerer import Answerer
from src.config import AppConfig, visa_patterns
from src.filtering.visa import VisaDetector
from src.models import JobListing
from src.sources.orchestrator import SearchOrchestrator

LISTINGS = [
    JobListing(source="linkedin", external_id="1", url="https://www.linkedin.com/jobs/view/1", title="Backend Engineer",
               company="Acme", location="Berlin, Germany",
               description="Python Django AWS Docker Kafka. Visa sponsorship provided. Send your CV to careers@acme.de"),
    JobListing(source="linkedin", external_id="2", url="https://www.linkedin.com/jobs/view/2", title="Backend Engineer",
               company="Beta", location="London, UK", description="Python Django. Visa sponsorship available."),
    JobListing(source="indeed", external_id="3", url="https://in.indeed.com/3", title="Backend Engineer",
               company="Gamma", location="Pune, India", description="Python"),
]


class FakeNotifier:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def record(*args, **kwargs):
            self.calls.append(name)
        return record


class NoLLM:
    model = "none"

    async def json(self, *a, **k):
        from src.llm.ollama_client import LLMError
        raise LLMError("offline")


def test_search_then_apply(memdb, prof, answers, monkeypatch, tmp_path):
    cfg = AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"], "ats_polling": False, "boards": []},
                                    "tailoring": {"generate_pdf": False}})
    searcher = SearchOrchestrator(cfg, prof, VisaDetector(visa_patterns()))

    async def fake_collect(report):
        return [listing.model_copy() for listing in LISTINGS]

    monkeypatch.setattr(searcher, "collect", fake_collect)
    report = asyncio.run(searcher.run())
    assert report.new == 3 and len(report.queued) == 2
    assert asyncio.run(searcher.run()).new == 0  # dedupe

    sent = {}

    async def fake_send(secrets, to, subject, body, attachment):
        sent.update(to=to, attachment=attachment)
        return "<id@gmail.com>"

    monkeypatch.setattr(apply_mod.email_apply, "send", fake_send)
    monkeypatch.setattr(apply_mod, "RESUME_DIR", tmp_path, raising=False)
    import src.tailoring.tailor as tailor_mod
    monkeypatch.setattr(tailor_mod, "RESUME_DIR", tmp_path)

    notifier = FakeNotifier()
    orch = apply_mod.ApplyOrchestrator(cfg, prof, answers, None, NoLLM(), notifier)
    outcomes = asyncio.run(orch.run_cycle())
    statuses = {j.company: j.status for j in memdb.Job.select()}
    assert statuses == {"Acme": "email_sent", "Beta": "manual_pending", "Gamma": "filtered"}, outcomes
    assert sent["to"] == "careers@acme.de" and Path(sent["attachment"]).exists()
    assert notifier.calls.count("email_sent") == 1 and notifier.calls.count("manual") == 1


FORM = """<html><body>
<p>Thank you for your interest in Acme.</p>
<form id="f" onsubmit="event.preventDefault(); document.body.innerHTML='<h1>Thank you for applying!</h1>';">
  <label for="fn">First Name *</label><input id="fn" required>
  <label for="ln">Last Name *</label><input id="ln" required>
  <label for="em">Email *</label><input id="em" type="email" required>
  <label for="cv">Resume/CV *</label><input id="cv" type="file" required>
  <label for="sp">Will you require visa sponsorship? *</label>
  <select id="sp" required><option value="">Select...</option><option>Yes</option><option>No</option></select>
  <fieldset><legend>Are you authorized to work in the UK? *</legend>
    <label><input type="radio" name="auth" value="y" required> Yes</label>
    <label><input type="radio" name="auth" value="n"> No</label></fieldset>
  <label><input type="checkbox" id="c" required> I agree to the privacy policy</label>
  <label><input type="checkbox" id="m"> Send me marketing newsletters</label>
  <label><input type="checkbox" id="cm" required> I agree to the terms and consent to updates about future job opportunities</label>
  <button type="submit">Submit application</button>
</form></body></html>"""


@pytest.mark.parametrize("dry_run", [True, False])
def test_form_engine(prof, answers, tmp_path, dry_run):
    playwright = pytest.importorskip("playwright.async_api")
    page_file = tmp_path / "form.html"
    page_file.write_text(FORM, encoding="utf-8")
    resume = tmp_path / "resume.docx"
    resume.write_bytes(b"fake")

    async def run():
        async with playwright.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium not installed: {exc}")
            page = await browser.new_page()
            result = await GreenhouseApplier().apply(page, page_file.as_uri(), Answerer(prof, answers, None, False),
                                                     resume, dry_run, tmp_path / "shot.png")
            marketing = None if not dry_run else await page.is_checked("#m")
            await browser.close()
            return result, marketing

    result, marketing = asyncio.run(run())
    if dry_run:
        assert result.status == "dry_run", result.error
        assert marketing is False
    else:
        assert result.status == "submitted", result.error
