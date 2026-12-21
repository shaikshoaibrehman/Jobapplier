from __future__ import annotations

import datetime as dt
import json
import logging
from zoneinfo import ZoneInfo
from html import escape
from pathlib import Path

from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

from src import db
from src.ats import AUTO_ATS

log = logging.getLogger(__name__)


def split_message(text: str, limit: int = 3800) -> list[str]:
    """Split on blank lines (then single newlines) so HTML tags, which never span lines here, stay intact."""
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(block[:cut])
            block = block[cut:].lstrip("\n")
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


def local_time(value: dt.datetime | str | None = None, fmt: str = "%d %b %H:%M") -> str:
    """Show times in the user's timezone (config scheduler.timezone, default IST); the DB stores UTC."""
    from src.config import config

    tz = ZoneInfo(config().scheduler.timezone)
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value) if value else None
    when = (value or db.utcnow()).replace(tzinfo=dt.timezone.utc).astimezone(tz)
    label = "IST" if config().scheduler.timezone == "Asia/Kolkata" else when.tzname()
    return f"{when.strftime(fmt)} {label}"


def flag(code: str | None) -> str:
    if not code or len(code) != 2 or not code.isalpha():
        return "🌍"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in code.upper())


def job_line(job: db.Job) -> str:
    return (f"<b>{escape(job.title)}</b>\n🏢 {escape(job.company)}  |  {flag(job.country_code)} "
            f"{escape(job.location_raw or job.country_code or '')}")


def visa_line(job: db.Job) -> str:
    label = {"yes": "Visa sponsorship mentioned", "likely": "Likely sponsors"}.get(job.visa_status, "Visa unclear")
    extra = f" ({escape(job.visa_type)})" if job.visa_type else ""
    sponsor = "  |  on official sponsor register" if job.known_sponsor else ""
    return f"🛂 {label}{extra}  {job.visa_confidence:.0%}{sponsor}"


def manual_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Done, applied", callback_data=f"applied:{job_id}"),
         InlineKeyboardButton("❌ Not interested", callback_data=f"reject:{job_id}")],
        [InlineKeyboardButton("👥 Get a referral", callback_data=f"referral:{job_id}")],
    ])


def referral_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("👥 Get a referral", callback_data=f"referral:{job_id}")]])


class Notifier:
    def __init__(self, bot: Bot | None, chat_id: str):
        self.bot, self.chat_id = bot, chat_id

    @property
    def enabled(self) -> bool:
        return bool(self.bot and self.chat_id)

    async def text(self, message: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
        if not self.enabled:
            log.info("[telegram disabled] %s", message)
            return
        try:
            chunks = split_message(message)
            for i, chunk in enumerate(chunks):
                await self.bot.send_message(self.chat_id, chunk, parse_mode=ParseMode.HTML,
                                            disable_web_page_preview=True,
                                            reply_markup=keyboard if i == len(chunks) - 1 else None)
        except TelegramError as exc:
            log.warning("Telegram send failed: %s", exc)

    async def document(self, path: str | Path, caption: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
        if not self.enabled:
            log.info("[telegram disabled] %s (%s)", caption, path)
            return
        try:
            with open(path, "rb") as fh:
                await self.bot.send_document(self.chat_id, fh, caption=caption[:1024], parse_mode=ParseMode.HTML,
                                             reply_markup=keyboard)
        except (TelegramError, OSError) as exc:
            log.warning("Telegram document send failed (%s), sending text instead", exc)
            await self.text(caption, keyboard)

    async def photo(self, path: str | None, caption: str) -> None:
        if not (self.enabled and path and Path(path).exists()):
            return
        try:
            with open(path, "rb") as fh:
                await self.bot.send_document(self.chat_id, fh, caption=caption[:1024], parse_mode=ParseMode.HTML)
        except (TelegramError, OSError) as exc:
            log.warning("Telegram screenshot send failed: %s", exc)

    async def new_jobs(self, jobs: list[db.Job], duplicates: int = 0) -> None:
        """One short summary per search. Each job gets exactly one detailed message later (applied/emailed/manual)."""
        if not jobs:
            return
        auto = sum(1 for j in jobs if j.ats_type in AUTO_ATS)
        by_source: dict[str, int] = {}
        for j in jobs:
            by_source[j.source] = by_source.get(j.source, 0) + 1
        sources = ", ".join(f"{escape(s)} {n}" for s, n in sorted(by_source.items(), key=lambda kv: -kv[1]))
        await self.text(
            f"🔍 <b>{len(jobs)} new matching job(s)</b> queued\n"
            f"🤖 Auto-apply possible (company ATS): {auto}\n"
            f"📬 Will need you (LinkedIn/Indeed/etc.): {len(jobs) - auto}\n"
            f"🗂 Sources: {sources}"
            + (f"\n♻️ Skipped {duplicates} duplicate(s) of roles you already got" if duplicates else "")
        )

    async def applied(self, job: db.Job, resume: db.ResumeVersion, confirmation: str, dry_run: bool = False) -> None:
        keywords = json.loads(resume.keywords_added or "[]")
        adj = json.loads(resume.experience_adjustment or "{}")
        head = "🧪 DRY RUN (form filled, not submitted)" if dry_run else f"✅ AUTO-APPLIED ({escape(job.ats_type or 'web form')})"
        caption = (f"{head}  ⏰ {local_time()}\n{job_line(job)}\n{visa_line(job)}\n📄 Resume tailored: +{len(keywords)} keywords"
                   f"{', experience stated as ' + escape(str(adj.get('stated'))) if adj.get('rule') == 'round_up' else ''}\n"
                   f"🔖 {escape(confirmation or '')}\n🔗 {escape(job.url)}")
        # A referral still helps after applying: recruiters look up referred applications first.
        await self.document(resume.best_path, caption, None if dry_run else referral_keyboard(job.id))

    async def email_sent(self, job: db.Job, resume: db.ResumeVersion, to: str, subject: str) -> None:
        caption = (f"📧 EMAIL APPLICATION SENT  ⏰ {local_time()}\n{job_line(job)}\n📨 To: {escape(to)}\n✉️ {escape(subject)}\n"
                   f"📄 Tailored resume attached\n🔗 {escape(job.url)}")
        await self.document(resume.best_path, caption)

    async def manual(self, job: db.Job, resume: db.ResumeVersion | None, reason: str, url: str | None,
                     screenshot: str | None = None) -> None:
        caption = (f"📬 MANUAL APPLY NEEDED  #{job.id}  ⏰ {local_time()}\n{job_line(job)}\n{visa_line(job)}\n🎯 Match {job.relevance:.0%}\n"
                   f"❓ Reason: {escape(reason)}\n🔗 {escape(url or job.url)}\n"
                   f"Tailored resume attached. Tap a button (or /approve {job.id}) once done.")
        if resume:
            await self.document(resume.best_path, caption, manual_keyboard(job.id))
        else:
            await self.text(caption, manual_keyboard(job.id))
        await self.photo(screenshot, f"Screenshot for #{job.id} ({escape(reason[:200])})")

    async def ask_questions(self, job: db.Job, questions: list[str]) -> None:
        """One message per unanswered form question. Replying to it saves the answer (remembered for all future
        forms); when every question is answered the application is retried automatically."""
        if not self.enabled:
            return
        await self.text(f"✍️ <b>#{job.id} {escape(job.company)}</b>: the form needs {len(questions)} answer(s) "
                        f"from you. <b>Reply</b> to each question below (swipe left on it). I'll remember your "
                        f"answers for future forms and retry this application once all are answered.")
        for i, question in enumerate(questions, 1):
            try:
                msg = await self.bot.send_message(
                    self.chat_id, f"❓ #{job.id} ({i}/{len(questions)}): <b>{escape(question)}</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=ForceReply(input_field_placeholder=f"Answer for #{job.id}"[:64]))
            except TelegramError as exc:
                log.warning("Could not send question for #%s: %s", job.id, exc)
                continue
            db.AskedQuestion.insert(message_id=msg.message_id, job_id=job.id, question=question) \
                .on_conflict_ignore().execute()

    async def outreach_sent(self, contact: db.OutreachContact, followup: bool = False) -> None:
        head = "🔁 COLD EMAIL FOLLOW-UP" if followup else "📨 COLD EMAIL SENT"
        kind = {"role": "recruiting address", "named": "recruiter (listed by the company)",
                "job_post": "from a job post", "general": "general inbox"}.get(contact.kind, contact.kind)
        await self.text(f"{head}  ⏰ {local_time()}\n🏢 {escape(contact.company)}  {flag(contact.country)}\n"
                        f"📧 {escape(contact.email)} ({kind})\n✉️ {escape(contact.subject or '')}"
                        + ("" if followup else "\n📄 Default resume attached"))

    async def outreach_reply(self, contact: db.OutreachContact, sender: str, text: str, opted_out: bool) -> None:
        head = "🚫 Company asked not to be contacted" if opted_out else "📩 HR REPLIED to your cold email!"
        await self.text(f"{head}  ⏰ {local_time()}\n🏢 {escape(contact.company)}\n👤 {escape(sender)}\n"
                        f"💬 {escape(text[:600])}" + ("" if opted_out else "\n\nCheck your Gmail and reply soon."))

    async def alert(self, message: str) -> None:
        await self.text(f"⚠️ <b>Agent alert</b>\n{escape(message)}")
