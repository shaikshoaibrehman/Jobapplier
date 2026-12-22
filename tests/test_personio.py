"""Personio ATS (Germany, Netherlands, Spain, Austria): detection, job feed, applier registration."""
import asyncio

import httpx
import pytest

from src.ats import AUTO_ATS, application_url, detect_ats
from src.sources import ats_boards

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs>
  <position>
    <id>1234567</id><subcompany>Acme GmbH</subcompany><office>Berlin</office><office>Munich</office>
    <name>Python Backend Engineer</name><createdAt>2026-12-01T10:00:00+00:00</createdAt>
    <jobDescriptions><jobDescription><name>Tasks</name><value>&lt;p&gt;Build FastAPI services&lt;/p&gt;</value>
    </jobDescription></jobDescriptions>
  </position>
  <position><id>99</id><name>Office Manager</name><office>Berlin</office></position>
</workzag-jobs>"""


def test_detect_personio_urls():
    assert detect_ats("https://acme.jobs.personio.de/job/1234567?language=en") == ("personio", "acme", "1234567")
    assert detect_ats("https://acme-gmbh.jobs.personio.com/job/42") == ("personio", "acme-gmbh", "42")
    assert detect_ats("https://acme.jobs.personio.de/") == ("personio", "acme", None)
    assert "personio" in AUTO_ATS
    assert application_url("personio", "acme", "1") == "https://acme.jobs.personio.de/job/1?language=en"


def _fetch(handler):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ats_boards.personio(client, "acme", lambda t, d="": "python" in t.lower())
    return asyncio.run(run())


def test_personio_feed_parsed_and_filtered():
    jobs = _fetch(lambda r: httpx.Response(200, text=FEED))
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.title, j.company, j.location) == ("Python Backend Engineer", "Acme GmbH", "Berlin, Munich")
    assert j.ats_type == "personio" and j.ats_job_id == "1234567" and "FastAPI" in j.description
    assert j.apply_url == "https://acme.jobs.personio.de/job/1234567?language=en"


def test_personio_missing_board_is_not_found():
    with pytest.raises(ats_boards.NotFound):
        _fetch(lambda r: httpx.Response(404))
    with pytest.raises(ats_boards.NotFound):
        _fetch(lambda r: httpx.Response(200, text="<html>no jobs</html>"))


def test_personio_applier_registered_and_enabled():
    from src.applying.ats_appliers import APPLIERS
    from src.config import AppConfig

    assert "personio" in APPLIERS and "personio" in AppConfig().apply.ats_enabled
