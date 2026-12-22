"""Warm companies (replied / interviewed) go first and skip the per-company limit."""
import asyncio

from src import db, warm
from src.config import AppConfig


def test_warm_companies_and_priority(memdb, prof, answers, monkeypatch):
    from src.applying import orchestrator as apply_mod

    hot_job = db.Job.create(source="x", fingerprint="h", url="h", title="T", company="Hot Co", status="applied")
    db.Application.create(job=hot_job, method="ats", status="submitted", company="Hot Co", got_interview=True)
    db.OutreachContact.create(email="hr@warm.io", domain="warm.io", company="Warm IO", status="replied")
    hot = warm.companies()
    assert warm.is_warm("Hot Co", hot) and warm.is_warm("Warm IO", hot) and not warm.is_warm("Cold Co", hot)

    db.Job.create(source="lever", fingerprint="c", url="c", title="T", company="Cold Co", relevance=0.9, ats_type="lever")
    db.Job.create(source="indeed", fingerprint="w", url="w", title="T2", company="Hot Co", relevance=0.2)
    for i in range(3):  # Hot Co is over the 3-per-company limit
        db.Job.create(source="x", fingerprint=f"m{i}", url=f"m{i}", title=f"R{i}", company="Hot Co", status="manual_pending")
    seen = []

    async def fake_process(self, job, dry_run=False, capped=False, **kw):
        seen.append(job.company)
        return "ok"

    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "process", fake_process)
    asyncio.run(apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None).run_cycle())
    assert seen[0] == "Hot Co"
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert orch._company_capped("Hot Co") and warm.is_warm("Hot Co")


def test_warm_boards(memdb):
    from src.filtering.sponsor_registers import normalize_company

    db.AtsCompany.create(ats="greenhouse", token="acmewidgets")
    assert [b.token for b in warm.boards({normalize_company("Acme Widgets")})] == ["acmewidgets"]
