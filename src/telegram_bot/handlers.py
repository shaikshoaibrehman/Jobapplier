from __future__ import annotations

import logging
from html import escape
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from src import db
from src.agent import Agent
from src.telegram_bot.notifier import job_line, local_time, split_message

log = logging.getLogger(__name__)

HELP = """<b>Job Applier Agent</b>
/status – agent health, queue
/jobs [n] – recent matching jobs
/applied [n] – auto-applied (web forms)
/emails [n] – email applications
/pending – jobs waiting for your manual apply
/approve &lt;id&gt; – mark a manual job as applied
/reject &lt;id&gt; – ignore a job
/cv &lt;id&gt; – resend the tailored resume for a job
/referral &lt;id&gt; – who to ask at that company + a ready referral note
Reply to a ❓ form question to answer it – the application is retried automatically
/answers – form answers you've given (reused on future forms); /forget &lt;n&gt; to delete one
/conversion [days] – which sources/countries lead to interviews; /interview &lt;id&gt; – flag an interview
/titles – suggest extra job titles to search (you tap to add)
/resumecheck – check your resume for weak spots (numbers, wording, length)
/search – run a search now
/apply – run an apply cycle now
/outreach – cold emails to HR: stats + last 10
/optout &lt;email or domain&gt; – never cold-email them again
/coldemail on|off – start / stop cold emails to HR
/applyemail on|off – start / stop job-application emails (off = sent to you as manual applies)
/naukrigulf on|off – Naukrigulf search; /source &lt;naukrigulf|gulftalent|wellfound&gt; on|off
/pause, /resume – stop / restart the scheduler (incl. cold emails)
/digest – daily summary now
/stats [days] – funnel stats
/settings – current config summary"""


def _agent(ctx: ContextTypes.DEFAULT_TYPE) -> Agent:
    return ctx.application.bot_data["agent"]


def _arg_int(ctx: ContextTypes.DEFAULT_TYPE, default: int | None = None) -> int | None:
    try:
        return int(ctx.args[0])
    except (IndexError, ValueError, TypeError):
        return default


def _count(ctx: ContextTypes.DEFAULT_TYPE, default: int, high: int) -> int:
    return max(1, min(_arg_int(ctx, default) or default, high))


async def _reply(update: Update, text: str) -> None:
    for chunk in split_message(text):
        await update.effective_message.reply_text(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def _job_rows(jobs, extra=lambda j: "") -> str:
    return "\n\n".join(f"#{j.id} {job_line(j)}\n🎯 {j.relevance:.0%} | {escape(j.status)} {extra(j)}\n"
                       f"<a href=\"{escape(j.url)}\">open</a>" for j in jobs) or "Nothing yet."


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    agent = _agent(ctx)
    s = agent.secrets
    ok_llm, llm_msg = await agent.llm.health()
    checks = [
        ("Telegram", bool(s.telegram_bot_token and s.telegram_chat_id), ""),
        ("Gmail", bool(s.gmail_address and s.gmail_app_password), "set GMAIL_ADDRESS / GMAIL_APP_PASSWORD"),
        ("Profile", agent.prof.name != "Your Full Name", "fill config/profile.yaml"),
        ("Ollama", ok_llm, llm_msg),
        ("Keywords", bool(agent.cfg.search.keywords), "set search.keywords in config.yaml"),
    ]
    lines = [f"{'✅' if ok else '❌'} {name}{'' if ok else ' – ' + escape(hint)}" for name, ok, hint in checks]
    await _reply(update, "👋 <b>Job Applier Agent</b>\n" + "\n".join(lines) + "\n\n" + HELP)


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, HELP)


async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    agent = _agent(ctx)
    q = lambda st: db.Job.select().where(db.Job.status == st).count()  # noqa: E731
    state = "⏸ Paused" if db.is_paused() else "✅ Agent running"
    busy = [n for n, lock in (("searching", agent.search_lock), ("applying", agent.apply_lock)) if lock.locked()]
    await _reply(update, (
        f"{state}{' (' + ', '.join(busy) + ')' if busy else ''}\n"
        f"🕐 Last search: {local_time(last) if (last := db.get_setting('last_search_at')) else 'never'}\n"
        f"⏳ Queued: {q('queued')}  |  📬 Manual pending: {q('manual_pending')}\n"
        f"✅ Applied today: {db.count_applications_since(db.day_start())}/{agent.cfg.apply.max_per_day}\n"
        f"🏢 ATS boards tracked: {db.AtsCompany.select().where(db.AtsCompany.active == True).count()}\n"  # noqa: E712
        f"📨 Cold emails: {'ON' if db.switch_on('coldemail') else 'OFF'} (/coldemail)  |  "
        f"📧 Application emails: {'ON' if db.switch_on('applyemail') else 'OFF'} (/applyemail)"
    ))


async def jobs(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = _count(ctx, 10, 30)
    rows = db.Job.select().where(db.Job.status != "filtered").order_by(db.Job.found_at.desc()).limit(n)
    await _reply(update, _job_rows(rows))


async def applied(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = _count(ctx, 10, 30)
    rows = db.Job.select().where(db.Job.status == "applied").order_by(db.Job.updated_at.desc()).limit(n)
    await _reply(update, _job_rows(rows, lambda j: f"via {escape(j.ats_type or '')}"))


async def emails(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = _count(ctx, 10, 30)
    rows = db.Job.select().where(db.Job.status == "email_sent").order_by(db.Job.updated_at.desc()).limit(n)
    await _reply(update, _job_rows(rows, lambda j: f"→ {escape(j.apply_email or '')}"))


async def pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db.Job.select().where(db.Job.status == "manual_pending").order_by(db.Job.relevance.desc()).limit(30)
    await _reply(update, "📬 <b>Waiting for you</b>\n\n" + _job_rows(
        rows, lambda j: f"\n❓ {escape((j.status_reason or '')[:120])}\n/approve {j.id}  /reject {j.id}  /cv {j.id}"))


def _mark(job_id: int, status: str) -> db.Job | None:
    job = db.Job.get_or_none(db.Job.id == job_id)
    if not job:
        return None
    job.set_status(status, "confirmed by user" if status == "manual_done" else "rejected by user")
    if status == "manual_done":
        db.Application.update(status="manual_done").where(
            db.Application.job == job, db.Application.status == "manual_pending").execute()
    return job


async def approve(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    job_id = _arg_int(ctx)
    job = _mark(job_id, "manual_done") if job_id else None
    await _reply(update, f"✅ Marked #{job_id} as applied." if job else "Usage: /approve &lt;id&gt;")


async def reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    job_id = _arg_int(ctx)
    job = _mark(job_id, "ignored") if job_id else None
    await _reply(update, f"❌ Ignored #{job_id}." if job else "Usage: /reject &lt;id&gt;")


async def cv(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    job_id = _arg_int(ctx)
    resume = (db.ResumeVersion.select().where(db.ResumeVersion.job == job_id)
              .order_by(db.ResumeVersion.created_at.desc()).first()) if job_id else None
    if not resume:
        await _reply(update, "No tailored resume for that job yet. Usage: /cv &lt;id&gt;")
        return
    job, agent = resume.job, _agent(ctx)
    caption = f"📄 Resume for #{job.id}\n{job_line(job)}\n🔗 {escape(job.url)}"
    if Path(resume.best_path).exists():
        await agent.notifier.document(resume.best_path, caption)
        return
    await _reply(update, "That resume was removed by the automatic cleanup; making a fresh one…")

    async def rebuild():
        from src.tailoring.tailor import prepare_resume

        fresh = await prepare_resume(job, agent.applier.tailor, agent.cfg.tailoring.generate_pdf)
        await agent.notifier.document(fresh.best_path, caption)

    ctx.application.create_task(_guarded(agent, "Resume rebuild", rebuild()))


async def _send_referral(update: Update, ctx: ContextTypes.DEFAULT_TYPE, job_id: int) -> None:
    from src import referral

    job = db.Job.get_or_none(db.Job.id == job_id)
    if not job:
        await _reply(update, "Job not found. Usage: /referral &lt;id&gt;")
        return
    agent = _agent(ctx)
    years = agent.applier.tailor.base(None).years_text
    links = referral.search_links(job.company, job.title)
    await _reply(update, (
        f"👥 <b>Referral for #{job.id}</b> – {escape(job.title)} @ {escape(job.company)}\n\n"
        f"1️⃣ Find people: <a href=\"{escape(links['engineers'])}\">engineers in this role</a> · "
        f"<a href=\"{escape(links['recruiters'])}\">recruiters</a>\n"
        f"2️⃣ Send a connection request with this note (under 300 chars):\n\n"
        f"<code>{escape(referral.note(agent.prof, job.company, job.title, years))}</code>\n\n"
        f"3️⃣ If they're already a connection, send this message instead:\n\n"
        f"<code>{escape(referral.message(agent.prof, job.company, job.title, years, job.url))}</code>\n\n"
        f"Tip: 2nd-degree connections and people who studied/worked where you did reply most often."
    ))


async def resumecheck(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    from src import resume_check

    agent = _agent(ctx)
    issues = resume_check.check(agent.prof)
    await _reply(update, escape(resume_check.report(issues, [])) + "\n\n⏳ Writing suggested rewrites…")

    async def rewrites():
        suggestions = await resume_check.suggest(agent.llm, agent.prof)
        if suggestions:
            await agent.notifier.text(escape(resume_check.report([], suggestions).split("\n", 1)[1]))
        else:
            await agent.notifier.text("No rewrite suggestions (Ollama not running, or bullets already strong).")

    ctx.application.create_task(_guarded(agent, "Resume check", rewrites()))


async def on_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Your reply to a form question: remember the answer; retry the application when all are answered."""
    from src.applying.orchestrator import RETRY_REASON, TERMINAL_STATUSES
    from src.applying.question_answerer import remember_answer

    msg = update.effective_message
    asked = db.AskedQuestion.get_or_none(db.AskedQuestion.message_id == msg.reply_to_message.message_id)
    if not asked:
        await _reply(update, "That message isn't a form question. Reply to a ❓ question message.")
        return
    answer = (msg.text or "").strip()
    if not answer:  # never overwrite a good remembered answer with an empty one
        await _reply(update, "Please type your answer (the message was empty).")
        return
    remember_answer(asked.question, answer)
    asked.answered = True
    asked.save()
    left = db.AskedQuestion.select().where(db.AskedQuestion.job_id == asked.job_id,
                                           db.AskedQuestion.answered == False).count()  # noqa: E712
    note = f"✅ Saved (also used on future forms):\n<b>{escape(asked.question)}</b> → {escape(answer)}"
    if left:
        await _reply(update, f"{note}\n\n{left} more question(s) for #{asked.job_id}.")
        return
    job = db.Job.get_or_none(db.Job.id == asked.job_id)
    if not job or job.status in TERMINAL_STATUSES:  # e.g. you already applied yourself or rejected it
        status = job.status.replace("_", " ") if job else "gone"
        await _reply(update, f"{note}\n\nNo retry: #{asked.job_id} is already {escape(status)}.")
        return
    await _reply(update, f"{note}\n\n🔁 All answered. Retrying #{asked.job_id} now…")
    if job:
        job.set_status("queued", RETRY_REASON)
        agent = _agent(ctx)

        async def retry():
            outcomes = await agent.apply_cycle(force=True, job_ids=[job.id])
            if not outcomes:
                await agent.notifier.text(f"#{job.id} is queued and will be retried in the next apply cycle "
                                          f"(another apply batch is running).")
            else:
                await agent.notifier.text("🔁 Retry result: " + escape(outcomes[0]))

        ctx.application.create_task(_guarded(agent, "Retry", retry()))


async def answers_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db.LearnedAnswer.select().order_by(db.LearnedAnswer.created_at.desc()).limit(40)
    lines = [f"{r.id}. {escape(r.label or r.question)} → <b>{escape(r.answer)}</b>" for r in rows]
    await _reply(update, "🧠 <b>Remembered form answers</b> (/forget &lt;number&gt; to delete)\n\n"
                 + ("\n".join(lines) or "None yet. Answer ❓ questions by replying to them."))


async def forget_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = _arg_int(ctx)
    deleted = db.LearnedAnswer.delete().where(db.LearnedAnswer.id == n).execute() if n else 0
    await _reply(update, f"🗑 Forgot answer {n}." if deleted else "Usage: /forget &lt;number from /answers&gt;")


async def referral_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    job_id = _arg_int(ctx)
    if not job_id:
        await _reply(update, "Usage: /referral &lt;job id&gt; (ids are shown in job messages and /pending)")
        return
    await _send_referral(update, ctx, job_id)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    allowed = ctx.application.bot_data.get("chat_id")
    if allowed and str(update.effective_chat.id) != str(allowed):
        return
    await query.answer()
    action, _, raw_id = (query.data or "").partition(":")
    if action == "titles":
        await _titles_button(update, ctx, raw_id)
        return
    if not raw_id.isdigit():
        return
    if action == "referral":
        await _send_referral(update, ctx, int(raw_id))
        return
    job = _mark(int(raw_id), "manual_done" if action == "applied" else "ignored")
    if job:
        note = "\n\n✅ Marked as applied" if action == "applied" else "\n\n❌ Marked not interested"
        try:
            if query.message.caption is not None:
                await query.edit_message_caption((query.message.caption_html or "") + note, parse_mode=ParseMode.HTML)
            else:
                await query.edit_message_text((query.message.text_html or "") + note, parse_mode=ParseMode.HTML)
        except Exception as exc:
            log.debug("Could not edit message: %s", exc)


async def _guarded(agent: Agent, name: str, coro) -> None:
    """Background tasks started from commands must report failures instead of dying silently."""
    try:
        await coro
    except Exception as exc:
        log.exception("%s command failed", name)
        await agent.notifier.alert(f"{name} command failed: {type(exc).__name__}: {exc}")


async def search_now(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    agent = _agent(ctx)

    async def run():
        report = await agent.search_cycle(force=True)
        if report is None:
            await agent.notifier.text("A search is already running.")
        elif not report.queued:
            await agent.notifier.text(f"🔍 Search done: {report.found} scanned, {report.new} new, none passed filters.")

    ctx.application.create_task(_guarded(agent, "Search", run()))
    await _reply(update, "🔍 Search started…")


async def apply_now(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    agent = _agent(ctx)

    async def run():
        outcomes = await agent.apply_cycle(force=True)
        await agent.notifier.text("🧾 Apply cycle: " + (escape("\n".join(outcomes)) if outcomes else "nothing to do"))

    ctx.application.create_task(_guarded(agent, "Apply", run()))
    await _reply(update, "🚀 Apply cycle started…")


async def pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_setting("paused", 1)
    await _reply(update, "⏸ Paused. /resume to continue.")


async def resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    db.set_setting("paused", 0)
    await _reply(update, "▶️ Resumed.")


async def digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, await _agent(ctx).digest_text())


async def stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, _agent(ctx).stats_text(_count(ctx, 7, 365)))


async def outreach(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    agent = _agent(ctx)
    C, D = db.OutreachContact, db.OutreachDomain
    count = lambda *statuses: C.select().where(C.status.in_(statuses)).count()  # noqa: E731
    recent = C.select().where(C.sent_at.is_null(False)).order_by(C.sent_at.desc()).limit(10)
    lines = [f"• {escape(c.company)} – {escape(c.email)} ({escape(c.status)}, {local_time(c.sent_at)})" for c in recent]
    await _reply(update, (
        f"📨 <b>Cold emails</b> ({'on' if agent.cfg.outreach.enabled else 'off'})\n"
        f"Today: {agent.outreach.sent_today()}/{agent.cfg.outreach.max_per_day}\n"
        f"Company sites scanned: {D.select().count()} | HR emails found: {C.select().count()} "
        f"| waiting to send: {count('new')}\n"
        f"Sent: {count('sent', 'followed_up', 'replied', 'bounced', 'opted_out')} | "
        f"followed up: {count('followed_up')} | 📩 replied: {count('replied')} | bounced: {count('bounced')} | "
        f"opted out: {count('opted_out')}\n\n" + ("\n".join(lines) or "Nothing sent yet.")
    ))


SWITCHES = {
    "coldemail": ("📨 Cold emails to HR", "No cold emails will be sent; finding HR emails also stops."),
    "applyemail": ("📧 Job-application emails", "Jobs that ask for an emailed CV come to you as manual applies."),
    "naukrigulf": ("🌴 Naukrigulf search", "Naukrigulf won't be searched."),
    "gulftalent": ("🌴 GulfTalent search", "GulfTalent won't be searched."),
    "wellfound": ("🚀 Wellfound search", "Wellfound won't be searched."),
}


async def _switch(update: Update, ctx: ContextTypes.DEFAULT_TYPE, name: str) -> None:
    label, off_note = SWITCHES[name]
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "off"):
        db.set_switch(name, arg == "on")
    state = db.switch_on(name)
    text = f"{label}: <b>{'ON ✅' if state else 'OFF ⏸'}</b>"
    if arg not in ("on", "off"):
        text += f"\nUse /{name} on or /{name} off"
    elif not state:
        text += f"\n{off_note}\nTurn back on with /{name} on"
    await _reply(update, text)


async def titles_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Suggest extra job titles; nothing is added until you tap."""
    from src import titles

    agent = _agent(ctx)
    current = (agent.prof.target_titles or []) + agent.cfg.search.keywords
    suggestions = await titles.suggest(agent.llm, agent.prof, current)
    if not suggestions:
        await _reply(update, "No new titles to suggest. Approved: " + escape(", ".join(titles.approved()) or "none"))
        return
    buttons = [[InlineKeyboardButton(f"➕ {t}", callback_data=f"titles:{i}")] for i, t in enumerate(suggestions)]
    buttons.append([InlineKeyboardButton("✅ Add all", callback_data="titles:all"),
                    InlineKeyboardButton("❌ None", callback_data="titles:none")])
    await update.effective_message.reply_text(
        "🔎 <b>Extra job titles you could also be searched for</b>\nTap to add (searched from the next cycle):",
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def _titles_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE, choice: str) -> None:
    from src import titles

    options = titles.pending()
    if choice == "all":
        picked = options
    elif choice.isdigit() and int(choice) < len(options):
        picked = [options[int(choice)]]
    else:
        picked = []
    if not picked:
        await update.effective_message.reply_text("No titles added.")
        return
    merged = titles.approve(picked)
    agent = _agent(ctx)
    titles.apply_to(agent.cfg, agent.prof, agent.searcher)
    await update.effective_message.reply_text(f"✅ Added: {escape(', '.join(picked))}\nAll extra titles: "
                                              f"{escape(', '.join(merged))}")


async def conversion_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    from src import conversion

    days = _arg_int(ctx) or 30
    await _reply(update, conversion.report(days))


async def interview_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    from src import conversion

    job_id = _arg_int(ctx)
    if job_id and conversion.mark_interview(job_id):
        await _reply(update, f"🎉 Marked #{job_id} as an interview. It now counts in /conversion.")
    else:
        await _reply(update, "Usage: /interview &lt;job id&gt; (a job you applied to)")


SCRAPED_SOURCES = ("naukrigulf", "gulftalent", "wellfound")


async def naukrigulf_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _switch(update, ctx, "naukrigulf")


async def source_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/source <naukrigulf|gulftalent|wellfound> on|off"""
    name = (ctx.args[0].lower() if ctx.args else "")
    if name not in SCRAPED_SOURCES:
        states = ", ".join(f"{s}: {'ON' if db.switch_on(s) else 'OFF'}" for s in SCRAPED_SOURCES)
        await _reply(update, f"Usage: /source &lt;name&gt; on|off\n{states}")
        return
    ctx.args = ctx.args[1:]
    await _switch(update, ctx, name)


async def coldemail(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _switch(update, ctx, "coldemail")


async def applyemail(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _switch(update, ctx, "applyemail")


async def optout(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    from src.outreach.campaign import opt_out

    if not ctx.args or "." not in ctx.args[0]:
        await _reply(update, "Usage: /optout hr@company.com  or  /optout company.com")
        return
    opt_out(ctx.args[0])
    await _reply(update, f"🚫 {escape(ctx.args[0])} will never be cold-emailed.")


async def settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    c = _agent(ctx).cfg
    await _reply(update, (
        f"⚙️ <b>Settings</b>\nKeywords: {escape(', '.join(c.search.keywords))}\n"
        f"Locations: {escape(', '.join(c.search.locations))}\n"
        f"Sites: {escape(', '.join(c.search.jobspy_sites))} + boards {escape(', '.join(c.search.boards))} + ATS APIs\n"
        f"Visa required: {c.filters.require_visa} (min conf {c.filters.visa_min_confidence})\n"
        f"Min match: {c.filters.min_relevance} | auto-apply ≥ {c.apply.min_relevance_to_auto_apply}\n"
        f"Caps: {c.apply.max_per_day}/day, {c.apply.email_max_per_day} emails/day, "
        f"{c.apply.max_per_company_30d}/company/30d\n"
        f"Experience round-up: {c.tailoring.experience_round_up} year(s)\n"
        f"Intervals: search {c.scheduler.search_interval_minutes}m, apply {c.scheduler.apply_interval_minutes}m"
    ))


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram polling hits brief network drops (ReadError); PTB retries on its own, so log one line, no traceback."""
    from telegram.error import NetworkError, TimedOut

    if isinstance(ctx.error, (NetworkError, TimedOut)):
        log.warning("Telegram network hiccup (auto-retrying): %s", ctx.error)
    else:
        log.error("Telegram handler error", exc_info=ctx.error)


def register(app: Application, chat_id: str) -> None:
    app.add_error_handler(on_error)
    app.bot_data["chat_id"] = chat_id
    only_me = filters.Chat(chat_id=int(chat_id)) if chat_id else filters.ALL
    commands = {
        "start": start, "help": help_cmd, "status": status, "jobs": jobs, "applied": applied, "emails": emails,
        "pending": pending, "approve": approve, "reject": reject, "cv": cv, "search": search_now, "apply": apply_now,
        "pause": pause, "resume": resume, "digest": digest, "stats": stats, "settings": settings,
        "outreach": outreach, "optout": optout, "coldemail": coldemail, "applyemail": applyemail,
        "naukrigulf": naukrigulf_cmd, "source": source_cmd, "conversion": conversion_cmd, "interview": interview_cmd,
        "titles": titles_cmd,
        "referral": referral_cmd, "resumecheck": resumecheck, "answers": answers_cmd, "forget": forget_cmd,
    }
    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler, filters=only_me))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(only_me & filters.REPLY & filters.TEXT & ~filters.COMMAND, on_reply))
