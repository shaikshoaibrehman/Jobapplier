"""Naukrigulf / GulfTalent / Wellfound HTML boards: parsing, title filter, block cooldown, switch. No network."""
import asyncio

import httpx

from src import db
from src.sources import boards, scraped

NAUKRIGULF_HTML = """<html><body>
<div class="ng-box srp-tuple">
  <a class="info-position" href="/python-developer-jobs-in-dubai-uae-1?xz=1">Python Developer</a>
  <p class="info-org">Acme Tech LLC</p><li class="info-loc">Dubai</li>
  <p class="info-desc">Build FastAPI services. Visa provided.</p>
</div>
<div class="ng-box srp-tuple">
  <a class="info-position" href="/sales-executive-2">Sales Executive</a>
  <p class="info-org">Retail Co</p><li class="info-loc">Dubai</li>
</div>
<div class="ng-box srp-tuple"><p>card without a link</p></div>
</body></html>"""


def _run(handler, name="naukrigulf", keywords=("Python Developer",)):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await scraped.fetch(name, client, list(keywords), lambda t, d="": "python" in t.lower(), delay=0)
    return asyncio.run(go())


def test_naukrigulf_parse_and_title_filter(memdb):
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, text=NAUKRIGULF_HTML)

    jobs = _run(handler)
    assert len(urls) == len(scraped.GULF)  # one keyword x 6 Gulf locations
    assert urls[0] == "https://www.naukrigulf.com/python-developer-jobs-in-uae"
    assert len(jobs) == 1  # same URL on every page is kept once; Sales filtered out
    job = jobs[0]
    assert job.source == "naukrigulf" and job.company == "Acme Tech LLC"
    assert job.url == "https://www.naukrigulf.com/python-developer-jobs-in-dubai-uae-1"
    assert job.location == "Dubai, UAE" and "FastAPI" in job.description


def test_block_pauses_site_for_3h(memdb):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429)

    assert _run(handler) == [] and len(calls) == 1
    assert scraped.cooling("naukrigulf")
    assert _run(handler) == [] and len(calls) == 1  # paused: no requests at all


def test_switch_off_skips_site(memdb):
    db.set_switch("naukrigulf", False)
    assert _run(lambda r: httpx.Response(200, text=NAUKRIGULF_HTML)) == []


def test_boards_registered():
    for name in ("naukrigulf", "gulftalent", "wellfound"):
        assert name in boards.BOARDS
