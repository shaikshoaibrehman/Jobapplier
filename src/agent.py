"""Wires search, apply, digest and health checks together. Used by the scheduler, Telegram and CLI."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

import httpx
from peewee import fn

from src import db, housekeeping, learning, titles
from src.applying.orchestrator import ApplyOrchestrator
from src.config import SPONSOR_DIR, answers, companies, config, profile, secrets, visa_patterns
from src.filtering.sponsor_registers import SponsorIndex
from src.filtering.visa import VisaDetector
from src.filtering.ai_screen import AIScreener
from src.sources.sponsor_targets import SponsorTargets
from src.llm.providers import is_local, make_llm
from src.outreach.campaign import Outreach, OutreachReport
from src.sources.orchestrator import SearchOrchestrator, SearchReport, source_counts_since, sync_seed_companies
from src.telegram_bot.notifier import Notifier, flag, local_time
from src.utils import USER_AGENT

log = logging.getLogger(__name__)


class Agent:
    def __init__(self, notifier: Notifier):
        self.cfg, self.prof, self.secrets = config(), profile(), secrets()
        titles.apply_to(self.cfg)  # extra job titles you approved with /titles
        self.notifier = notifier
        self.llm = make_llm(self.secrets, self.cfg.llm)
        self.screen_llm = make_llm(self.secrets, self.cfg.llm, purpose="screen")
        self.sponsors = SponsorIndex(SPONSOR_DIR)
        self.sponsors.load()
        self.visa = VisaDetector(visa_patterns(), self.sponsors.lookup)
        f = self.cfg.filters
        # AI screening: "auto" = on with a hosted AI (Gemini/Groq), off with local Ollama (too slow for many calls)
        screening = f.ai_screening is True or (f.ai_screening == "auto" and not is_local(self.secrets))
        screener = AIScreener(self.screen_llm, self.prof, (self.prof.target_titles or []) + self.cfg.search.keywords,
                              self.cfg.tailoring.experience_round_up, f.ai_screening_max_per_cycle) if screening else None
        self.searcher = SearchOrchestrator(self.cfg, self.prof, self.visa, screener,
                                           SponsorTargets(self.sponsors, self.cfg.search.sponsor_probe_per_cycle))
        self.applier = ApplyOrchestrator(self.cfg, self.prof, answers(), self.secrets, self.llm, notifier)
        self.outreach = Outreach(self.cfg, self.prof, self.secrets, self.llm, notifier, self.applier.tailor)
        self.search_lock, self.apply_lock, self.outreach_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        sync_seed_companies(companies())
        # Jobs left "applying" by a previous run that was stopped mid-job would otherwise never be retried.
        stuck = db.Job.update(status="queued", status_reason="retry after restart").where(
            db.Job.status == "applying").execute()
        if stuck:
            log.info("Re-queued %d job(s) interrupted by the last shutdown", stuck)
        housekeeping.clean(self.cfg.housekeeping)

    # ---------- cycles ----------
    async def search_cycle(self, dry_run: bool = False, force: bool = False) -> SearchReport | None:
        if (db.is_paused() and not force) or self.search_lock.locked():
            return None
        async with self.search_lock:
            if self.cfg.sponsor_registers.enabled and self.sponsors.stale(self.cfg.sponsor_registers.refresh_days):
                await self.sponsors.refresh()
            report = await self.searcher.run(dry_run=dry_run)
            if not dry_run:
                await self.notifier.new_jobs(report.queued, report.duplicates)
                for site in report.blocked:
                    await self.alert_once(f"blocked:{site}", f"{site} is blocking this internet connection (rate limit "
                                          f"/ captcha). Paused for {self.cfg.search.blocked_cooldown_minutes} min; other "
                                          f"sources keep running.", 12)
                await self._source_health(report)
            return report

    async def apply_cycle(self, dry_run: bool = False, force: bool = False, job_ids: list[int] | None = None) -> list[str]:
        if (db.is_paused() and not force) or self.apply_lock.locked():
            return []
        async with self.apply_lock:
            ok, message = await self.llm.health()
            if not ok:
                await self.alert_once("llm", f"{message}. Resumes will use your base profile until fixed.", 6)
            started = db.utcnow()
            outcomes = await self.applier.run_cycle(dry_run=dry_run, job_ids=job_ids)
            if outcomes:
                log.info("Apply cycle: %s", outcomes)
        if not dry_run and self.cfg.outreach.referrals:
            await self.send_referrals(started)
        if not dry_run:
            await self.daily_follow_ups()
        return outcomes

    async def daily_follow_ups(self) -> int:
        """Follow-ups to emailed applications, checked at most once every 20 hours."""
        last = db.get_setting("follow_up_checked_at")
        if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=20):
            return 0
        db.set_setting("follow_up_checked_at", db.utcnow().isoformat())
        try:
            return await self.applier.follow_up_applications()
        except Exception as exc:
            log.warning("Follow-ups failed: %s", exc)
            return 0

    async def send_referrals(self, since) -> int:
        """Recruiter/referral email for strong matches applied to in this batch (counts in the cold-email cap)."""
        J, sent = db.Job, 0
        jobs = J.select().where(J.status.in_(("applied", "email_sent")), J.updated_at >= since,
                                J.relevance >= self.cfg.outreach.referral_min_relevance)
        async with self.outreach_lock:
            for job in jobs:
                try:
                    sent += bool(await self.outreach.referral_for_job(job))
                except Exception as exc:  # a referral problem must never break applying
                    log.warning("Referral email for #%s failed: %s", job.id, exc)
        return sent

    async def outreach_cycle(self, dry_run: bool = False, force: bool = False) -> OutreachReport | None:
        if self.outreach_lock.locked() or (db.is_paused() and not force):
            return None
        if not db.switch_on("coldemail") and not force:
            async with self.outreach_lock:  # cold emails off: still read the inbox and answer HR replies
                await self.outreach.inbox()
            return None
        async with self.outreach_lock:
            report = await self.outreach.cycle(dry_run=dry_run)
            if report.scanned:
                log.info("Outreach scanned %d sites, %d emails found: %s", len(report.scanned), report.found,
                         "; ".join(report.scanned))
            if report.note.startswith(("send failed", "follow-up failed")):
                await self.alert_once("outreach_send", f"Cold email {report.note}", 6)
            if report.bounced >= 3:
                await self.alert_once("outreach_bounces", f"{report.bounced} cold emails bounced in one cycle. "
                                      "Bounces hurt your Gmail reputation; consider /coldemail off and checking "
                                      "/outreach.", 6)
            if report.search_blocked:
                await self.alert_once("ddg_blocked", "Web search (DuckDuckGo) is rate-limiting; company website "
                                      "lookup paused for 3h. Sites known from job listings are still scanned.", 12)
            return report

    # ---------- health ----------
    async def alert_once(self, key: str, message: str, hours: float) -> None:
        last = db.get_setting(f"alert:{key}")
        if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=hours):
            return
        db.set_setting(f"alert:{key}", db.utcnow().isoformat())
        await self.notifier.alert(message)

    async def _source_health(self, report: SearchReport) -> None:
        names = {"jobspy", *self.cfg.search.boards}
        for name in names:
            failed = any(k.startswith(f"{name}:") for k in report.errors)
            key = f"fail:{name}"
            if name in report.sources_ok or not failed:
                db.set_setting(key, 0)
                db.set_setting(f"alert:src:{name}", "")  # next outage alerts immediately
                continue
            count = int(db.get_setting(key, "0")) + 1
            db.set_setting(key, count)
            if count >= 3:  # first alert at 3 failures, then a reminder every 6h while still broken
                sample = next(v for k, v in report.errors.items() if k.startswith(f"{name}:"))
                await self.alert_once(f"src:{name}", f"Source '{name}' has failed {count} cycles in a row: {sample}", 6)
        last_new = db.get_setting("last_new_job_at")
        hours = self.cfg.scheduler.health_no_jobs_hours
        if last_new and db.utcnow() - dt.datetime.fromisoformat(last_new) > dt.timedelta(hours=hours):
            await self.alert_once("no_jobs", f"No new jobs found in the last {hours}h. Check sources / keywords.", hours)

    async def track_outcomes(self, limit: int = 30) -> int:
        """Mark applied jobs whose posting disappeared (often means the role was filled). At most once per 20h."""
        last = db.get_setting("outcomes_checked_at")
        if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=20):
            return 0
        db.set_setting("outcomes_checked_at", db.utcnow().isoformat())
        since = db.utcnow() - dt.timedelta(days=45)
        jobs = list(db.Job.select().where(
            db.Job.status.in_(["applied", "email_sent", "manual_done"]), db.Job.closed_at.is_null(),
            db.Job.updated_at >= since, db.Job.source.not_in(["linkedin", "indeed", "glassdoor", "google"]),
        ).order_by(db.Job.updated_at.asc()).limit(limit))
        closed = 0
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
            for job in jobs:
                await asyncio.sleep(0.5)
                try:
                    resp = await client.get(job.url)
                except httpx.HTTPError:
                    continue
                if resp.status_code in (404, 410):
                    job.closed_at = db.utcnow()
                    job.save()
                    closed += 1
        return closed

    # ---------- reporting ----------
    def stats_text(self, days: int = 7) -> str:
        since = db.utcnow() - dt.timedelta(days=days)
        counts = db.status_counts(since)
        found = sum(counts.values())
        passed = found - counts.get("filtered", 0)
        apps = (db.Application.select(db.Application.method, db.Application.status, fn.COUNT(db.Application.id).alias("n"))
                .where(db.Application.created_at >= since).group_by(db.Application.method, db.Application.status))
        by = {(a.method, a.status): a.n for a in apps}
        return (f"📈 <b>Last {days} day(s)</b>\n"
                f"🔍 New jobs seen: {found}\n🛂 Passed visa+match filters: {passed}\n"
                f"✅ Auto-applied (web): {by.get(('ats', 'submitted'), 0)}  |  ❌ web failed→manual: {by.get(('ats', 'failed'), 0)}\n"
                f"📧 Emailed: {by.get(('email', 'submitted'), 0)}\n"
                f"📬 Manual handoffs: {by.get(('manual', 'manual_pending'), 0) + by.get(('manual', 'manual_done'), 0)}\n"
                f"⏳ Still queued: {db.Job.select().where(db.Job.status == 'queued').count()}")

    async def digest_text(self) -> str:
        since = db.utcnow() - dt.timedelta(days=1)
        runs = db.SearchRun.select(fn.SUM(db.SearchRun.found).alias("f"), fn.COUNT(db.SearchRun.id).alias("n")) \
            .where(db.SearchRun.ran_at >= since).get()
        counts = db.status_counts(since)
        visa_yes = db.Job.select().where(db.Job.found_at >= since, db.Job.visa_status == "yes").count()
        countries = sorted(source_counts_since(since).items(), key=lambda kv: -kv[1])[:10]
        pending = db.Job.select().where(db.Job.status == "manual_pending").count()
        total_apps = db.Application.select().where(db.Application.status == "submitted").count()
        await self.track_outcomes()
        closed = db.Job.select().where(db.Job.closed_at.is_null(False)).count()
        avg = db.Job.select(fn.AVG(db.Job.relevance)).where(db.Job.status.in_(["applied", "email_sent"])).scalar() or 0
        return (
            f"📊 <b>DAILY DIGEST — {local_time(fmt='%d %b %Y')}</b>\n"
            f"🔍 Search calls: {runs.n or 0}  |  listings scanned: {runs.f or 0}\n"
            f"📥 New jobs: {sum(counts.values())}  (passed filters: {sum(counts.values()) - counts.get('filtered', 0)})\n"
            f"🛂 Visa explicitly mentioned: {visa_yes}\n"
            f"✅ Web applied: {db.count_applications_since(since, method='ats')}  |  "
            f"📧 Emailed: {db.count_applications_since(since, method='email')}\n"
            f"📬 Manual pending (all time): {pending}  |  ⏳ queued: {counts.get('queued', 0)}\n"
            f"🌍 Countries: {' '.join(f'{flag(c)}{n}' for c, n in countries) or '-'}\n"
            f"🗂 Applied-to postings since closed (likely filled): {closed}\n"
            f"📈 All-time applications: {total_apps}  |  avg match {avg:.0%}\n"
            f"/pending to see jobs waiting for you"
        )

    async def send_digest(self) -> None:
        await self.notifier.text(await self.digest_text())
        housekeeping.clean(self.cfg.housekeeping)  # daily: delete resumes/screenshots no longer needed
        if (boost := learning.weekly()) and any(boost.values()):
            await self.notifier.text("📈 Doing best lately, now prioritised: " + ", ".join(
                boost["sources"] + boost["countries"]))
