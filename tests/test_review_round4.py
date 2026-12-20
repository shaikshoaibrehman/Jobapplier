"""Regression tests for review round 3 (SmartRecruiters paging/parallel, Telegram splitting, alerts, outcomes)."""
import asyncio
import datetime as dt
import re

import httpx

from src import db
from src.agent import Agent
from src.sources import ats_boards
from src.sources.jobspy_source import google_time_phrase
from src.sources.orchestrator import SearchReport
from src.telegram_bot.notifier import split_message


def test_google_time_phrase_matches_jobspy():
    assert google_time_phrase(24) == "since yesterday"
    assert google_time_phrase(72) == "in the last 3 days"
    assert google_time_phrase(100) == "in the last week"


def test_smartrecruiters_paginates_skips_known_and_survives_detail_errors(memdb):
    db.Job.create(source="smartrecruiters", fingerprint="k", url="u", title="Backend Engineer", company="Acme",
                  ats_type="smartrecruiters", ats_token="acme", ats_job_id="1")
    detail_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/postings"):
            offset = int(request.url.params["offset"])
            ids = range(offset + 1, min(offset + 100, 150) + 1)
            return httpx.Response(200, json={"totalFound": 150, "content": [
                {"id": str(i), "name": "Backend Engineer" if i in (1, 2, 120, 130) else "Sales",
                 "location": {"city": "Berlin", "country": "de"}} for i in ids]})
        job_id = path.rsplit("/", 1)[-1]
        detail_calls.append(job_id)
        if job_id == "130":
            return httpx.Response(500)
        return httpx.Response(200, json={"jobAd": {"sections": {"jobDescription": {"text": "<p>Visa sponsorship</p>"}}}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ats_boards.smartrecruiters(client, "acme", lambda t, d="": "Engineer" in t)

    jobs = asyncio.run(run())
    assert sorted(detail_calls) == ["120", "130", "2"]  # job 1 already known, page 2 fetched
    assert sorted(j.ats_job_id for j in jobs) == ["120", "2"]  # 130 failed but others survived


def test_split_message_keeps_tags_intact():
    blocks = [f"#{i} <b>Job title number {i}</b>\n<a href=\"https://x/{i}\">open</a>" for i in range(300)]
    chunks = split_message("\n\n".join(blocks), limit=1000)
    assert len(chunks) > 1 and all(len(c) <= 1000 for c in chunks)
    for chunk in chunks:
        assert len(re.findall("<b>", chunk)) == len(re.findall("</b>", chunk))
    assert sum(c.count("<b>") for c in chunks) == 300


class FakeNotifier:
    def __init__(self):
        self.alerts = []

    async def alert(self, message):
        self.alerts.append(message)

    async def text(self, message, keyboard=None):
        pass


def _agent(notifier):
    agent = Agent.__new__(Agent)  # skip heavy init; only health/outcome logic is under test
    agent.notifier = notifier
    agent.cfg = type("C", (), {"search": type("S", (), {"boards": []})(),
                               "scheduler": type("H", (), {"health_no_jobs_hours": 6})()})()
    return agent


def test_source_alert_repeats_while_broken_and_resets(memdb):
    notifier = FakeNotifier()
    agent = _agent(notifier)
    broken = SearchReport(errors={"jobspy:kw @ UK": "blocked"})
    for _ in range(4):
        asyncio.run(agent._source_health(broken))
    assert len(notifier.alerts) == 1  # alert at cycle 3, cycle 4 throttled
    db.set_setting("alert:src:jobspy", (db.utcnow() - dt.timedelta(hours=7)).isoformat())
    asyncio.run(agent._source_health(broken))
    assert len(notifier.alerts) == 2  # reminder after 6h while still failing
    asyncio.run(agent._source_health(SearchReport(sources_ok={"jobspy"})))
    for _ in range(3):
        asyncio.run(agent._source_health(broken))
    assert len(notifier.alerts) == 3  # recovered then failed again -> alerts at once


def test_track_outcomes_runs_at_most_once_per_20h(memdb):
    agent = _agent(FakeNotifier())
    db.set_setting("outcomes_checked_at", db.utcnow().isoformat())
    assert asyncio.run(agent.track_outcomes()) == 0
