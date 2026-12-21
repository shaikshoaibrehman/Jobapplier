"""Job Applier Agent.

  python main.py --mode all                  # 24/7: Telegram bot + scheduled search/apply/digest
  python main.py --mode search [--dry-run]   # one search cycle
  python main.py --mode apply [--dry-run] [--job ID]
  python main.py --mode test-tailor (--job ID | --jd-file jd.txt --title T --company C)
  python main.py --mode test-email           # sends one test email with your base resume to yourself
  python main.py --mode outreach [--dry-run] # one cold-email cycle (dry run: find HR emails + show drafts)
  python main.py --mode test-outreach        # sends one cold email (with default resume) to yourself
  python main.py --mode test-llm             # checks every configured AI provider/model with your keys
  python main.py --mode refresh-sponsors     # download UK/NL official sponsor registers
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram import Bot
from telegram.ext import Application, ContextTypes

from src import db
from src.config import DB_PATH, RESUME_DIR, config, ensure_dirs, profile, secrets
from src.filtering.relevance import required_years
from src.telegram_bot.notifier import Notifier
from src.utils import setup_logging

log = logging.getLogger("main")


def build_agent(bot: Bot | None):
    from src.agent import Agent

    return Agent(Notifier(bot, secrets().telegram_chat_id))


# ---------------- 24/7 mode ----------------
def run_forever(with_scheduler: bool) -> None:
    s, cfg = secrets(), config()
    if not s.telegram_bot_token:
        sys.exit("TELEGRAM_BOT_TOKEN missing in .env — run: python setup_wizard.py")
    from src.telegram_bot.handlers import register

    async def on_start(application: Application) -> None:
        from src.applying.orchestrator import HANDLED_STATUSES

        J = db.Job
        handled = J.select().where(J.status.in_(HANDLED_STATUSES)).count()
        await agent.notifier.text(
            f"🤖 Job Applier Agent started.\n🧠 Memory: {J.select().count()} jobs seen, {handled} already applied, "
            f"sent to you or rejected (these are never sent again).\n/status for health, /help for commands.")

    app = Application.builder().token(s.telegram_bot_token).post_init(on_start).build()
    agent = build_agent(app.bot)
    app.bot_data["agent"] = agent
    register(app, s.telegram_chat_id)

    async def search_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await agent.search_cycle()
        except Exception as exc:
            log.exception("Search cycle crashed")
            await agent.alert_once("search_crash", f"Search cycle crashed: {exc}", 3)

    async def apply_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await agent.apply_cycle()
        except Exception as exc:
            log.exception("Apply cycle crashed")
            await agent.alert_once("apply_crash", f"Apply cycle crashed: {exc}", 3)

    async def outreach_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await agent.outreach_cycle()
        except Exception as exc:
            log.exception("Outreach cycle crashed")
            await agent.alert_once("outreach_crash", f"Cold-email cycle crashed: {exc}", 3)

    async def digest_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await agent.send_digest()

    if with_scheduler:
        sc = cfg.scheduler
        hh, mm = (int(x) for x in sc.digest_time.split(":"))
        jq = app.job_queue
        jq.run_repeating(search_job, interval=sc.search_interval_minutes * 60, first=15, name="search")
        jq.run_repeating(apply_job, interval=sc.apply_interval_minutes * 60, first=180, name="apply")
        if cfg.outreach.enabled:
            jq.run_repeating(outreach_job, interval=cfg.outreach.interval_minutes * 60, first=300, name="outreach")
        jq.run_daily(digest_job, time=dt.time(hh, mm, tzinfo=ZoneInfo(sc.timezone)), name="digest")
    log.info("Agent running (scheduler=%s). Press Ctrl+C to stop.", with_scheduler)
    app.run_polling(drop_pending_updates=True)


# ---------------- one-shot modes ----------------
async def with_bot(coro_factory):
    s = secrets()
    if s.telegram_bot_token:
        async with Bot(s.telegram_bot_token) as bot:
            return await coro_factory(build_agent(bot))
    return await coro_factory(build_agent(None))


def print_search(report) -> None:
    evs = sorted(report.evaluations, key=lambda e: (e.status != "queued", -e.relevance))
    print(f"\nScanned {report.found} listings, {report.new} new. Errors: {len(report.errors)}")
    for key, err in list(report.errors.items())[:10]:
        print(f"  ! {key}: {err[:150]}")
    print(f"\n{'STATUS':8} {'MATCH':5} {'VISA':12} {'CC':3} TITLE @ COMPANY  [reason]")
    for e in evs[:60]:
        L = e.listing
        print(f"{e.status:8} {e.relevance:5.2f} {e.visa.status + f' {e.visa.confidence:.2f}':12} {e.country or '--':3} "
              f"{L.title[:55]} @ {L.company[:30]}  [{e.reason or L.source}]")


async def test_tailor(agent, args) -> None:
    from src.tailoring import docx_builder
    from src.tailoring.tailor import prepare_resume

    if args.job:
        job = db.Job.get_by_id(args.job)
        rv = await prepare_resume(job, agent.applier.tailor, config().tailoring.generate_pdf)
        print(f"Resume: {rv.best_path}\nChanges: {rv.changes}\nKeywords: {rv.keywords_added}\n"
              f"Experience: {rv.experience_adjustment}")
        return
    if not args.jd_file:
        sys.exit("Use --job ID or --jd-file path")
    text = Path(args.jd_file).read_text(encoding="utf-8")
    job = SimpleNamespace(title=args.title or "Software Engineer", company=args.company or "Test Co", description=text,
                          required_years=required_years(text))
    t = await agent.applier.tailor.tailor(job.title, job.company, job.description, job.required_years)
    out = docx_builder.build(t, agent.prof, RESUME_DIR / "test_tailored.docx")
    print(json.dumps({"docx": str(out), "used_llm": t.used_llm, "years_text": t.years_text,
                      "experience_adjustment": t.experience_adjustment, "keywords_added": t.keywords_added,
                      "changes": t.changes, "summary": t.summary, "skills": t.skills}, indent=2))


async def test_email(agent, args) -> None:
    from src.applying import email_apply
    from src.tailoring import docx_builder

    s, prof = secrets(), profile()
    t = agent.applier.tailor.base(None)
    path = docx_builder.build(t, prof, RESUME_DIR / "test_base_resume.docx")
    job = SimpleNamespace(title="Test Role", company="Test Company", location_raw="London, UK")
    subject, body = await email_apply.compose(agent.llm, prof, job, t.years_text, [])
    try:
        msg_id = await email_apply.send(s, s.gmail_address, f"[TEST] {subject}", body, path)
    except Exception as exc:
        print_email_diagnosis(exc)
        return
    print(f"Sent test email to {s.gmail_address} (Message-ID {msg_id})\n\n{subject}\n\n{body}")


async def outreach_once(agent, args) -> None:
    report = await agent.outreach_cycle(dry_run=args.dry_run, force=True)
    print(f"\nCompany sites scanned this run: {len(report.scanned)} | emails found: {report.found}")
    for line in report.scanned:
        print(f"  - {line}")
    for email_address, subject, body in report.drafts:
        print(f"\n===== WOULD EMAIL: {email_address}\nSubject: {subject}\n\n{body}")
    for c in report.sent + report.followups:
        print(f"\nSENT to {c.email} ({c.company}): {c.subject}")
    if report.note:
        print(f"\nNote: {report.note}")
    C = db.OutreachContact
    print(f"\nTotals: contacts {C.select().count()} | new {C.select().where(C.status == 'new').count()} | "
          f"sent today {agent.outreach.sent_today()}/{agent.cfg.outreach.max_per_day}")


async def test_outreach(agent) -> None:
    from src.applying import email_apply
    from src.outreach import composer

    s = secrets()
    years = agent.applier.tailor.base(None).years_text
    subject, body = await composer.compose(agent.llm, agent.prof, "Example Corp", "A software company in London.",
                                           ["Python Developer"], years, agent.cfg.outreach.use_llm)
    try:
        msg_id = await email_apply.send(s, s.gmail_address, f"[TEST] {subject}", body, await agent.outreach.default_resume())
    except Exception as exc:
        print_email_diagnosis(exc)
        return
    print(f"Sent test cold email to {s.gmail_address} (Message-ID {msg_id})\n\n{subject}\n\n{body}")


def print_email_diagnosis(exc: Exception) -> None:
    from src.applying import email_apply

    print(f"\nEMAIL FAILED: {type(exc).__name__}: {exc}\n\nDiagnosis:")
    for line in email_apply.diagnose(secrets()):
        print(f"  {line}")
    print("\nIf a port says INTERCEPTED / blocked: run the agent on home Wi-Fi or a phone hotspot (off VPN).\n"
          "If it says '535 ... not accepted': create a new Gmail App Password and put it in .env.")


async def test_llm(agent) -> None:
    """Check every configured AI provider/model with a tiny JSON request, so problems show before real use."""
    import time

    from src.llm.providers import ChainLLM

    s = secrets()
    print(f"LLM_PROVIDERS = {s.llm_providers}")
    for purpose, llm in (("resume/emails", agent.llm), ("job screening", agent.screen_llm)):
        clients = llm.clients if isinstance(llm, ChainLLM) else [llm]
        print(f"\n== {purpose} ==")
        for client in clients:
            ok, msg = await client.health()
            print(f"  {type(client).__name__}: key/connection {'OK' if ok else 'PROBLEM - ' + msg}")
            for model in getattr(client, "models", [client.model]):
                single = getattr(client, "models", None) is not None
                if single:
                    saved, client.models = client.models, [model]
                start = time.monotonic()
                try:
                    data = await client.json("Return strict JSON only.", 'Return {"ok": true, "word": "hello"}')
                    print(f"    {model}: OK in {time.monotonic() - start:.1f}s -> {data}")
                except Exception as exc:
                    print(f"    {model}: FAILED - {str(exc)[:200]}")
                finally:
                    if single:
                        client.models = saved


async def run_once(args) -> None:
    if args.mode == "outreach":
        async def go(agent):
            await outreach_once(agent, args)
    elif args.mode == "test-llm":
        async def go(agent):
            await test_llm(agent)
    elif args.mode == "resume-check":
        async def go(agent):
            from src import resume_check

            issues = resume_check.check(agent.prof)
            print(resume_check.report(issues, await resume_check.suggest(agent.llm, agent.prof)))
    elif args.mode == "test-outreach":
        async def go(agent):
            await test_outreach(agent)
    elif args.mode == "refresh-sponsors":
        async def go(agent):
            await agent.sponsors.refresh()
    elif args.mode == "search":
        async def go(agent):
            report = await agent.search_cycle(dry_run=args.dry_run, force=True)
            print_search(report)
    elif args.mode == "apply":
        async def go(agent):
            outcomes = await agent.apply_cycle(dry_run=args.dry_run, force=True, job_ids=[args.job] if args.job else None)
            print("\n".join(outcomes) or "Nothing queued.")
    elif args.mode == "test-tailor":
        async def go(agent):
            await test_tailor(agent, args)
    else:
        async def go(agent):
            await test_email(agent, args)
    await with_bot(go)


def main() -> None:
    parser = argparse.ArgumentParser(description="Autonomous job applier agent")
    parser.add_argument("--mode", default="all",
                        choices=["all", "bot", "search", "apply", "outreach", "test-tailor", "test-email",
                                 "test-outreach", "resume-check", "test-llm", "refresh-sponsors"])
    parser.add_argument("--dry-run", action="store_true",
                        help="search: don't save; apply: fill but don't submit/send; outreach: find + draft, don't send")
    parser.add_argument("--job", type=int, help="job id (apply / test-tailor)")
    parser.add_argument("--jd-file", help="job description text file (test-tailor)")
    parser.add_argument("--title")
    parser.add_argument("--company")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(logging.DEBUG if args.verbose else logging.INFO)
    ensure_dirs()
    db.init_db(DB_PATH)
    log.info("Job memory (database): %s - %d jobs", DB_PATH, db.Job.select().count())
    if args.mode in ("all", "bot"):
        run_forever(with_scheduler=args.mode == "all")
    else:
        asyncio.run(run_once(args))


if __name__ == "__main__":
    main()
