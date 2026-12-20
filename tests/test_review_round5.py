"""Regression tests for review round 4 (multi-step forms, unknown applier, public board parsing)."""
import asyncio

import httpx
import pytest

from src.applying.ats_appliers import WorkableApplier, apply_in_browser
from src.applying.question_answerer import Answerer
from src.sources import boards

# Step 1 has a "Continue" button that is type=submit (common in real ATS); the real submit is on step 2.
MULTI_STEP = """<html><body>
<form onsubmit="event.preventDefault();
  if (document.getElementById('s2').style.display === 'none') {
    document.getElementById('s1').style.display = 'none'; document.getElementById('s2').style.display = 'block';
  } else { document.body.innerHTML = '<h1>Thank you for applying!</h1>'; }">
  <div id="s1">
    <label for="fn">First name *</label><input id="fn" required>
    <label for="em">Email *</label><input id="em" type="email" required>
    <button type="submit">Continue</button>
  </div>
  <div id="s2" style="display:none">
    <label for="cv">Resume *</label><input id="cv" type="file">
    <label for="ph">Phone *</label><input id="ph">
    <button type="submit">Submit application</button>
  </div>
</form></body></html>"""


def test_multi_step_form_reaches_real_submit(prof, answers, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    page_file = tmp_path / "multi.html"
    page_file.write_text(MULTI_STEP, encoding="utf-8")
    resume = tmp_path / "resume.docx"
    resume.write_bytes(b"fake")

    async def run():
        async with playwright.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch()
            except Exception as exc:
                pytest.skip(f"chromium not installed: {exc}")
            page = await browser.new_page()
            result = await WorkableApplier().apply(page, page_file.as_uri(), Answerer(prof, answers, None, False),
                                                   resume, False, tmp_path / "shot.png")
            await browser.close()
            return result

    result = asyncio.run(run())
    assert result.status == "submitted", result.error


def test_unknown_applier_fails_cleanly(prof, answers, tmp_path):
    result = asyncio.run(apply_in_browser("bamboohr", "https://x", Answerer(prof, answers, None, False),
                                          tmp_path / "r.docx", dry_run=True, headless=True, slow_mo=0,
                                          shot=tmp_path / "s.png"))
    assert result.status == "failed" and "bamboohr" in result.error


def _run(fetcher, handler, keywords=("Backend Engineer",)):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetcher(client, list(keywords), lambda t, d="": "Engineer" in t)
    return asyncio.run(go())


def test_arbeitnow_stops_at_empty_page():
    pages = []

    def handler(request):
        page = int(request.url.params["page"])
        pages.append(page)
        data = [{"slug": "a", "title": "Backend Engineer", "url": "https://x/a"}] if page == 1 else []
        return httpx.Response(200, json={"data": data})

    assert len(_run(boards.arbeitnow, handler)) == 1 and pages == [1, 2]


def test_remotive_dedupes_across_keywords():
    job = {"id": 7, "title": "Backend Engineer", "url": "https://x/7", "company_name": "Acme"}
    out = _run(boards.remotive, lambda r: httpx.Response(200, json={"jobs": [job]}),
               keywords=("Backend Engineer", "Python Engineer"))
    assert len(out) == 1


def test_remoteok_handles_missing_legal_notice_and_bad_format():
    jobs = [{"id": 1, "position": "Backend Engineer", "url": "https://x/1"}]
    assert len(_run(boards.remoteok, lambda r: httpx.Response(200, json=jobs))) == 1
    with_notice = [{"legal": "notice"}, *jobs]
    assert len(_run(boards.remoteok, lambda r: httpx.Response(200, json=with_notice))) == 1
    with pytest.raises(ValueError):
        _run(boards.remoteok, lambda r: httpx.Response(200, json={"error": "rate limited"}))
