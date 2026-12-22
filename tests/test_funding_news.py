"""Funding-news headlines -> company names -> job boards."""
import asyncio

import httpx

from src import db
from src.sources import funding_news


def test_company_names_from_headlines():
    titles = ["Berlin-based Acme Robotics raises €12M Series A to scale warehouse AI",
              "Zeta secures $5 million seed round", "Why remote work is here to stay",
              "Fintech startup PayLoop closes £3m funding"]
    assert funding_news.companies_from_headlines(titles) == ["Acme Robotics", "Zeta", "PayLoop"]


def test_run_finds_board_once_a_day(memdb):
    rss = "<rss><channel><item><title>Quantumleap raises $8M seed funding</title></item></channel></rss>"

    def handler(request):
        if request.url.host == "boards-api.greenhouse.io" and "/boards/quantumleap/jobs" in request.url.path:
            return httpx.Response(200, json={"jobs": [{"title": "Backend Engineer"}]})
        if request.url.host == "boards-api.greenhouse.io" and request.url.path.endswith("/boards/quantumleap"):
            return httpx.Response(200, json={"name": "Quantumleap"})
        if request.url.path.endswith("feed/") or request.url.path.endswith("/feed"):
            return httpx.Response(200, text=rss)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await funding_news.run(client)

    assert asyncio.run(go()) == [("greenhouse", "quantumleap", "Quantumleap")]
    assert db.AtsCompany.get(token="quantumleap").origin == "funding"
    assert asyncio.run(go()) == []  # once a day
