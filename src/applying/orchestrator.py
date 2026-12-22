from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from src import db, learning, warm
from src.applying import email_apply, workday
from src.applying.ats_appliers import ApplyResult, apply_in_browser
from src.applying.direct_lookup import DirectLookup
from src.applying.question_answerer import Answerer
from src.filtering.relevance import is_open_application
from src.applying.resolver import Resolution, _ats_resolution, resolve
from src.ats import AUTO_ATS
from src.utils import USER_AGENT
from src.config import SCREENSHOT_DIR, AppConfig, Answers, Profile, Secrets
from src.llm.ollama_client import OllamaClient
from src.tailoring.tailor import ResumeTailor, prepare_resume
from src.telegram_bot.notifier import Notifier

log = logging.getLogger(__name__)

TERMINAL_STATUSES = ["applied", "email_sent", "manual_done", "ignored"]
RETRY_REASON = "retry: answers given in Telegram"
COUNTRY_ZONES = {
    "GB": "Europe/London", "IE": "Europe/Dublin", "DE": "Europe/Berlin", "NL": "Europe/Amsterdam",
    "FR": "Europe/Paris", "BE": "Europe/Brussels", "LU": "Europe/Luxembourg", "CH": "Europe/Zurich",
    "AT": "Europe/Vienna", "ES": "Europe/Madrid", "PT": "Europe/Lisbon", "SE": "Europe/Stockholm",
    "DK": "Europe/Copenhagen", "FI": "Europe/Helsinki", "PL": "Europe/Warsaw", "IT": "Europe/Rome",
    "CZ": "Europe/Prague", "EE": "Europe/Tallinn", "LT": "Europe/Vilnius", "MT": "Europe/Malta",
    "CY": "Asia/Nicosia",
    "AE": "Asia/Dubai", "SA": "Asia/Riyadh", "QA": "Asia/Qatar", "KW": "Asia/Kuwait", "OM": "Asia/Muscat",
    "BH": "Asia/Bahrain", "SG": "Asia/Singapore", "MY": "Asia/Kuala_Lumpur", "JP": "Asia/Tokyo",
    "AU": "Australia/Sydney", "NZ": "Pacific/Auckland", "CA": "America/Toronto", "US": "America/New_York",
}


def missing_questions(error: str | None) -> list[str]:
    """'unanswered required fields: Country*; Degree*' -> ['Country*', 'Degree*']."""
    for prefix in ("unanswered required fields: ", "validation errors: "):
        if error and error.startswith(prefix):
            return list(dict.fromkeys(q.strip() for q in error[len(prefix):].split(";") if q.strip()))[:8]
    return []
HANDLED_STATUSES = ["applied", "email_sent", "manual_pending", "manual_done", "ignored"]
REAPPLY_AFTER = dt.timedelta(days=60)


def reapply_due(previous: db.Job) -> bool:
    """A role re-posted 60+ days after you applied, with no rejection, gets a fresh application."""
    if previous.status not in ("applied", "email_sent") or previous.updated_at > db.utcnow() - REAPPLY_AFTER:
        return False
    rejected = (db.Application.select().where(db.Application.job == previous)
                .where(db.Application.error.contains("reject")).exists())
    return not rejected and not db.get_setting(f"rejected:{previous.id}")


class ApplyOrchestrator:
    def __init__(self, cfg: AppConfig, prof: Profile, answers: Answers, secrets: Secrets, llm: OllamaClient,
                 notifier: Notifier):
        self.cfg, self.prof, self.answers, self.secrets = cfg, prof, answers, secrets
        self.llm, self.notifier = llm, notifier
        self.tailor = ResumeTailor(llm, prof, cfg.tailoring)
        self._lookup: DirectLookup | None = None

    def _daily_cap_left(self) -> int:
        return self.cfg.apply.max_per_day - db.count_applications_since(db.day_start())

    @staticmethod
    def _already_handled(job: db.Job) -> db.Job | None:
        """Last safety net: never apply to / send you a role that another job row already covered."""
        if not job.role_key:
            return None
        last = (db.Job.select().where(db.Job.role_key == job.role_key, db.Job.id != job.id,
                                      db.Job.status.in_(HANDLED_STATUSES))
                .order_by(db.Job.updated_at.desc()).first())
        return None if last and reapply_due(last) else last

    def _company_capped(self, company: str) -> str | None:
        """Too many jobs at one company look like spam to its recruiters and crowd out other companies.
        Counts every outcome (auto-applied, emailed, sent to you), not only successful auto-applies."""
        since = db.utcnow() - dt.timedelta(days=30)
        a = self.cfg.apply
        if db.count_applications_since(since, company=company) >= a.max_per_company_30d:
            return f"{a.max_per_company_30d} applications to this company in 30 days"
        handled = db.Job.select().where(db.fn.LOWER(db.Job.company) == company.lower(),
                                        db.Job.status.in_(HANDLED_STATUSES), db.Job.updated_at >= since).count()
        if handled >= a.max_jobs_per_company_30d:
            return f"{a.max_jobs_per_company_30d} jobs from this company already handled in 30 days"
        return None

    def _form_keeps_failing(self, company: str) -> bool:
        """Don't spend minutes opening a browser for a company whose form already failed repeatedly."""
        since = db.utcnow() - dt.timedelta(days=7)
        A = db.Application
        failures = A.select().where(A.method == "ats", A.status == "failed", A.created_at >= since,
                                    db.fn.LOWER(A.company) == company.lower()).count()
        return failures >= self.cfg.apply.skip_form_after_failures

    async def run_cycle(self, dry_run: bool = False, job_ids: list[int] | None = None) -> list[str]:
        if not self.cfg.apply.enabled and not job_ids:
            return []
        self._lookup = None  # fresh board cache and web-search budget each cycle
        db.Job.update(status="queued", updated_at=db.utcnow()).where(
            db.Job.status == "deferred", db.Job.updated_at < db.day_start()).execute()
        query = db.Job.select().where(db.Job.status == "queued")
        if job_ids:
            # Explicit retries may re-run failed/manual/filtered jobs, never ones already applied to.
            query = db.Job.select().where(db.Job.id.in_(job_ids), db.Job.status.not_in(TERMINAL_STATUSES))
        auto_first = db.Job.ats_type.in_(sorted(AUTO_ATS)).desc()  # real auto-applies before manual handoffs
        fresh = (db.Job.posted_at >= db.utcnow() - dt.timedelta(hours=48)).desc()  # recruiters read new ones first
        candidates = query.order_by(auto_first, fresh, db.Job.relevance.desc(), db.Job.found_at.desc()) \
            .limit(self.cfg.apply.batch_size * 20)
        hot = warm.companies()
        boost = learning.boosted()  # sources/countries that convert best (weekly)
        candidates = sorted(candidates, key=lambda j: (not warm.is_warm(j.company, hot),
                                                       not learning.is_boosted(j, boost)))
        jobs, seen_companies = [], set()
        for job in candidates:  # one job per company per batch, so no single company fills the queue
            if job.company.lower() in seen_companies and not job_ids:
                continue
            if not job_ids and not dry_run and job.ats_type in AUTO_ATS and not self.in_apply_window(job):
                continue  # submit when it's morning in the job's country; stays queued
            seen_companies.add(job.company.lower())
            jobs.append(job)
            if len(jobs) >= self.cfg.apply.batch_size:
                break
        outcomes = []
        for job in jobs:
            # The daily cap limits automatic submissions only; manual handoffs (resume + link) keep flowing.
            capped = not dry_run and self._daily_cap_left() <= 0
            result = await self.process(job, dry_run, capped, retry=bool(job_ids))
            outcomes.append(f"#{job.id} {job.company}: {result}")
        return outcomes

    async def process(self, job: db.Job, dry_run: bool = False, capped: bool = False, retry: bool = False) -> str:
        # A retry you asked for (answers given in Telegram) skips the company and failed-form limits.
        retry = retry or (job.status_reason or "").startswith(RETRY_REASON)
        if not dry_run and not retry and not warm.is_warm(job.company) and (why := self._company_capped(job.company)):
            job.set_status("ignored", f"company limit: {why}")
            return "skipped (company limit)"
        if is_open_application(job.title) and not retry and db.count_applications_since(
                db.utcnow() - dt.timedelta(days=30), company=job.company):
            job.set_status("ignored", "open application skipped: already applied to a role there this month")
            return "skipped (open application, already applied there)"
        if done := self._already_handled(job):
            job.set_status("filtered", f"duplicate: same role already {done.status} as #{done.id}")
            return f"skipped (already handled as #{done.id})"
        job.set_status("applying")
        resume = None
        try:
            resolution = await resolve(job)
            if resolution.method == "manual" and self.cfg.apply.direct_lookup:
                resolution = await self._find_on_company_portal(job, resolution)
            job.save()
            if capped and resolution.method in ("ats", "email"):
                job.set_status("deferred", f"daily auto-apply cap ({self.cfg.apply.max_per_day}) reached, retry tomorrow")
                return "deferred (daily cap)"
            previous = (db.ResumeVersion.select().where(db.ResumeVersion.job == job)
                        .order_by(db.ResumeVersion.created_at.desc()).first()) if retry else None
            resume = previous or await prepare_resume(job, self.tailor, self.cfg.tailoring.generate_pdf)
            if job.relevance < self.cfg.apply.min_relevance_to_auto_apply and not retry:
                return await self._manual(job, resume, f"match {job.relevance:.0%} below auto-apply threshold", resolution.url, dry_run=dry_run)
            if resolution.method == "ats" and resolution.ats in self.cfg.apply.ats_enabled:
                if resolution.ats == "workday" and not retry and workday.blocked(workday.host_of(resolution.url)):
                    return await self._manual(job, resume, "Workday site failed twice this week; skipped the browser",
                                              resolution.url, dry_run=dry_run)
                if not retry and self._form_keeps_failing(job.company):
                    return await self._manual(job, resume, f"{resolution.ats} form at {job.company} failed "
                                              f"repeatedly; skipped the browser to save time", resolution.url,
                                              dry_run=dry_run)
                return await self._apply_ats(job, resume, resolution, dry_run)
            if resolution.method == "email" and self.cfg.apply.email_enabled:
                if not db.switch_on("applyemail"):
                    return await self._manual(job, resume, f"email applying is off (/applyemail on) - send your "
                                              f"resume to {resolution.email}", resolution.url, dry_run=dry_run)
                return await self._apply_email(job, resume, resolution, dry_run)
            reason = resolution.reason or (f"{resolution.ats} disabled in config" if resolution.ats else "manual")
            return await self._manual(job, resume, reason, resolution.url, dry_run=dry_run)
        except Exception as exc:
            log.exception("Processing job %s failed", job.id)
            if resume:
                return await self._manual(job, resume, f"agent error: {type(exc).__name__}: {str(exc)[:150]}", job.url, dry_run=dry_run)
            job.set_status("failed", f"{type(exc).__name__}: {str(exc)[:300]}")
            await self.notifier.alert(f"Job #{job.id} ({job.title} @ {job.company}) failed before resume was ready: {exc}")
            return "failed"

    async def _find_on_company_portal(self, job: db.Job, resolution: Resolution) -> Resolution:
        """LinkedIn/Indeed/Glassdoor job -> same job on the company's own portal -> apply there instead."""
        if not job.company or job.company == "Unknown":
            return resolution
        if self._lookup is None:
            a = self.cfg.apply
            self._lookup = DirectLookup(a.direct_lookup_web_search, a.direct_lookup_web_per_cycle)
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20,
                                         follow_redirects=True) as client:
                ref = await self._lookup.find(client, job.company, job.title, job.country_code)
        except Exception as exc:
            log.info("Company-portal lookup failed for #%s: %s", job.id, exc)
            return resolution
        if not ref:
            return resolution
        log.info("#%s %s @ %s from %s found on the company's %s portal", job.id, job.title, job.company,
                 job.source, ref.ats)
        job.ats_type, job.ats_token, job.ats_job_id = ref
        found = _ats_resolution(ref.ats, ref.token, ref.job_id)
        job.apply_url = found.url
        found.reason = f"found on company portal ({ref.ats}) from {job.source}"
        return found

    def _answerer(self, job: db.Job, resume: db.ResumeVersion) -> Answerer:
        adj = json.loads(resume.experience_adjustment or "{}")
        return Answerer(self.prof, self.answers, self.llm, self.cfg.apply.llm_free_text_answers, job.title,
                        job.company, str(adj.get("stated") or ""), guess=self.cfg.apply.guess_unanswered,
                        cover_letter=resume.cover_letter, country=job.country_code)

    def in_apply_window(self, job: db.Job, now: dt.datetime | None = None) -> bool:
        """apply_windows: {"DE": "08:00-11:00", "default": ""} in the job country's local time. No window = always."""
        windows = self.cfg.apply.apply_windows
        window = windows.get((job.country_code or "").upper(), windows.get("default", "")) if windows else ""
        zone = COUNTRY_ZONES.get((job.country_code or "").upper())
        if not window or not zone:
            return True
        try:
            start, end = (dt.time.fromisoformat(t.strip()) for t in window.split("-"))
        except ValueError:
            log.warning("Bad apply window %r for %s; ignoring it", window, job.country_code)
            return True
        local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo(zone)).time()
        return start <= local < end if start <= end else (local >= start or local < end)

    async def follow_up_applications(self) -> int:
        """One short follow-up, in the same thread, to emailed applications sent 7-14 days ago with no reply.
        Counts in the daily application-email cap."""
        if not self.cfg.apply.follow_up_enabled or not self.secrets or not self.secrets.gmail_app_password:
            return 0
        A, now, sent = db.Application, db.utcnow(), 0
        due = (A.select(A, db.Job).join(db.Job)
               .where(A.method == "email", A.status == "submitted", A.confirmation.is_null(False),
                      A.created_at <= now - dt.timedelta(days=7), A.created_at >= now - dt.timedelta(days=14),
                      db.Job.follow_up_sent == False, db.Job.status == "email_sent"))  # noqa: E712
        for app in due:
            if db.count_applications_since(db.day_start(), method="email") + sent >= self.cfg.apply.email_max_per_day:
                break
            job = app.job
            if db.get_setting(f"app_replied:{app.id}") or not app.to_email:
                continue
            subject = f"Re: {app.subject}" if app.subject and not app.subject.lower().startswith("re:") \
                else (app.subject or f"Application for {job.title}")
            body = (f"Dear Hiring Team,\n\nI applied for the {job.title} role on {app.created_at:%d %B} and wanted to "
                    f"follow up. I'm still very interested and happy to share anything else you need, or to have a "
                    f"short call at your convenience.\n\nKind regards,\n"
                    + "\n".join(x for x in [self.prof.name, self.prof.phone, self.prof.email, self.prof.linkedin] if x))
            try:
                await email_apply.send(self.secrets, app.to_email, subject, body, None, app.confirmation)
            except Exception as exc:
                log.info("Follow-up for #%s failed: %s", job.id, exc)
                continue
            job.follow_up_sent = True
            job.save()
            sent += 1
            log.info("Follow-up sent to %s for #%s %s @ %s", app.to_email, job.id, job.title, job.company)
        return sent

    async def _verification_link(self, host: str, since: dt.datetime) -> str | None:
        """Poll Gmail for Workday's account-verification link; up to ~2 minutes."""
        from src.outreach import mailbox

        for _ in range(12):
            await asyncio.sleep(10)
            try:
                link = await asyncio.to_thread(mailbox.find_verification_link, self.secrets, host, since)
            except Exception as exc:
                log.info("Could not read Workday verification email: %s", exc)
                return None
            if link:
                return link
        return None

    async def _account_created(self, host: str, email: str, password: str) -> None:
        if self.notifier:
            await self.notifier.text(f"🔐 Workday account created for {host}\n📧 {email}\n🔑 <code>{password}</code>\n"
                                     f"(saved by the agent; keep it if you want to log in yourself)")

    async def _security_code(self, ats: str, submitted_at: dt.datetime) -> str | None:
        """Poll Gmail for the security code the ATS just emailed (Greenhouse); up to ~2 minutes."""
        from src.outreach import mailbox

        for _ in range(12):
            await asyncio.sleep(10)
            try:
                code = await asyncio.to_thread(mailbox.find_security_code, self.secrets, ats, submitted_at)
            except Exception as exc:
                log.info("Could not read security code from Gmail: %s", exc)
                return None
            if code:
                return code
        return None

    async def _apply_ats(self, job: db.Job, resume: db.ResumeVersion, res: Resolution, dry_run: bool) -> str:
        shot = SCREENSHOT_DIR / f"{job.id}_{res.ats}_{db.utcnow():%Y%m%d%H%M%S}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        result: ApplyResult = await apply_in_browser(
            res.ats, res.url, self._answerer(job, resume), Path(resume.best_path), dry_run=dry_run,
            headless=self.cfg.apply.headless, slow_mo=self.cfg.apply.slow_mo_ms, shot=shot,
            code_fetcher=self._security_code if self.secrets and self.secrets.gmail_app_password else None,
            account_email=getattr(self.secrets, "gmail_address", "") or "",
            link_fetcher=self._verification_link if self.secrets and self.secrets.gmail_app_password else None,
            on_account_created=self._account_created,
        )
        if res.ats == "workday":
            verify_pending = "verify" in (result.error or "").lower() and result.status == "failed"
            workday.record(workday.host_of(res.url), result.status in ("submitted", "dry_run") or verify_pending)
        if result.status in ("submitted", "dry_run"):
            db.Application.create(job=job, resume=resume, method="ats", status=result.status, company=job.company,
                                  confirmation=result.confirmation, screenshot_path=result.screenshot)
            confirmation = result.confirmation or ""
            if job.source not in AUTO_ATS:  # e.g. found on LinkedIn, applied on the company's own portal
                confirmation = f"found on {job.source}, applied on company portal | {confirmation}"
            job.set_status("queued" if dry_run else "applied", confirmation)
            await self.notifier.applied(job, resume, confirmation, dry_run=dry_run)
            return result.status
        db.Application.create(job=job, resume=resume, method="ats", status="failed", company=job.company,
                              error=result.error, screenshot_path=result.screenshot)
        return await self._manual(job, resume, f"{res.ats} auto-apply failed: {result.error}", res.url,
                                  result.screenshot, dry_run=dry_run, questions=missing_questions(result.error))

    async def _apply_email(self, job: db.Job, resume: db.ResumeVersion, res: Resolution, dry_run: bool) -> str:
        if not dry_run:
            if db.count_applications_since(db.day_start(), method="email") >= self.cfg.apply.email_max_per_day:
                job.set_status("deferred", "email daily cap reached, retry tomorrow")
                return "deferred (email cap)"
            domain = email_apply.email_domain(res.email)
            sent_to_domain = db.Application.select().where(
                db.Application.method == "email", db.Application.status == "submitted",
                db.Application.created_at >= db.day_start(), db.Application.to_email.endswith(f"@{domain}")).count()
            if sent_to_domain >= self.cfg.apply.email_max_per_domain_per_day:
                job.set_status("deferred", f"already emailed @{domain} {sent_to_domain}x today, retry tomorrow")
                return f"deferred (domain cap @{domain})"
        adj = json.loads(resume.experience_adjustment or "{}")
        subject, body = await email_apply.compose(self.llm, self.prof, job, str(adj.get("stated") or ""),
                                                  email_apply.keywords_of(resume), cover_letter=resume.cover_letter)
        if dry_run:
            log.info("[dry-run] Would email %s\nSubject: %s\n\n%s", res.email, subject, body)
            job.set_status("queued", "dry run")
            return f"dry_run (email to {res.email})"
        try:
            message_id = await email_apply.send(self.secrets, res.email, subject, body, Path(resume.best_path))
        except Exception as exc:
            db.Application.create(job=job, resume=resume, method="email", status="failed", company=job.company,
                                  to_email=res.email, subject=subject, body=body, error=str(exc)[:500])
            return await self._manual(job, resume, f"email send failed: {exc}", job.url, dry_run=dry_run)
        db.Application.create(job=job, resume=resume, method="email", status="submitted", company=job.company,
                              to_email=res.email, subject=subject, body=body, confirmation=message_id)
        job.apply_email = res.email
        job.set_status("email_sent", f"emailed {res.email}")
        await self.notifier.email_sent(job, resume, res.email, subject)
        return "email_sent"

    async def _manual(self, job: db.Job, resume: db.ResumeVersion | None, reason: str, url: str | None,
                      screenshot: str | None = None, *, dry_run: bool, questions: list[str] | None = None) -> str:
        if dry_run:
            job.set_status("queued", f"dry run: would hand off ({reason})")
            log.info("[dry-run] #%s would go to manual: %s | resume=%s", job.id, reason, resume and resume.best_path)
            return f"dry_run manual ({reason})"
        db.Application.create(job=job, resume=resume, method="manual", status="manual_pending", company=job.company,
                              error=reason, screenshot_path=screenshot)
        job.set_status("manual_pending", reason)
        await self.notifier.manual(job, resume, reason, url, screenshot)
        if questions and self.cfg.apply.ask_questions_on_telegram:  # optional: answer in Telegram, then retried
            await self.notifier.ask_questions(job, questions)
        return f"manual ({reason})"
