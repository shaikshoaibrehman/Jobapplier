"""Cold outreach: find HR/recruiting emails of companies hiring outside India and email them the default resume.

One cycle = check the inbox (bounces/replies/opt-outs) -> scan a few new company websites -> send at most one
email (or one follow-up), respecting the daily cap and minimum gap. Runs on its own schedule, next to search/apply.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import smtplib
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src import db
from src.applying import email_apply
from src.config import CONFIG_DIR, ROOT, AppConfig, Profile, Secrets, agencies
from src.filtering.sponsor_registers import normalize_company
from src.outreach import composer, domains, finder, mailbox, responder
from src.tailoring import docx_builder
from src.utils import USER_AGENT, safe_filename

log = logging.getLogger(__name__)

DEFAULT_RESUME_DIR = ROOT / "resumes" / "default"
ACTIVE = ("sent", "followed_up", "replied", "opted_out")  # a domain with any of these is never emailed again
KIND_ORDER = {"role": 0, "named": 1, "job_post": 2, "general": 3}
NO_DOMAIN_RETRY_DAYS = 30


@dataclass
class OutreachReport:
    scanned: list[str] = field(default_factory=list)
    found: int = 0
    sent: list[db.OutreachContact] = field(default_factory=list)
    followups: list[db.OutreachContact] = field(default_factory=list)
    replies: list[tuple[db.OutreachContact, str, str]] = field(default_factory=list)
    bounced: int = 0
    drafts: list[tuple[str, str, str]] = field(default_factory=list)
    search_blocked: bool = False
    note: str = ""


class Outreach:
    def __init__(self, cfg: AppConfig, prof: Profile, secrets: Secrets, llm, notifier, tailor):
        self.cfg, self.prof, self.secrets, self.llm = cfg, prof, secrets, llm
        self.notifier, self.tailor = notifier, tailor
        self.oc = cfg.outreach

    # ---------- default resume ----------
    async def default_resume(self) -> Path:
        """Built in a worker thread: PDF conversion drives Word and can take 10-30 s, which must not freeze the
        event loop (Telegram, search and apply share it)."""
        return await asyncio.to_thread(self._default_resume_sync)

    def _default_resume_sync(self) -> Path:
        """Built from profile.yaml; rebuilt whenever profile.yaml changes."""
        docx = DEFAULT_RESUME_DIR / f"{safe_filename(self.prof.name, 40)}_Resume.docx"
        profile_file = CONFIG_DIR / "profile.yaml"
        stale = not docx.exists() or (profile_file.exists() and profile_file.stat().st_mtime > docx.stat().st_mtime)
        if stale:
            docx_builder.build(self.tailor.base(None), self.prof, docx)
            if self.cfg.tailoring.generate_pdf:
                docx_builder.to_pdf(docx)
        pdf = docx.with_suffix(".pdf")
        return pdf if pdf.exists() and pdf.stat().st_mtime >= docx.stat().st_mtime else docx

    # ---------- counters ----------
    @staticmethod
    def sent_today() -> int:
        start = db.day_start()
        C = db.OutreachContact
        return C.select().where(C.sent_at >= start).count() + C.select().where(C.followup_at >= start).count()

    @staticmethod
    def last_sent_at() -> dt.datetime | None:
        C = db.OutreachContact
        times = [r for r in (C.select(db.fn.MAX(C.sent_at)).scalar(), C.select(db.fn.MAX(C.followup_at)).scalar()) if r]
        return max(times) if times else None

    # ---------- cycle ----------
    async def inbox(self) -> OutreachReport:
        """Inbox pass only (bounces, replies, automatic answers) - runs even while cold emails are off, so replies
        to emailed job applications are still answered."""
        report = OutreachReport()
        if self.secrets and self.secrets.gmail_app_password:
            await self._check_mailbox(report)
        return report

    async def cycle(self, dry_run: bool = False) -> OutreachReport:
        report = OutreachReport()
        if not self.oc.enabled:
            report.note = "outreach disabled in config"
            return report
        if not dry_run and self.secrets.gmail_address and self.secrets.gmail_app_password:
            await self._check_mailbox(report)
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
            await self._discover(client, report)
        if dry_run:
            for contact in self._next_contacts(5):
                d = db.OutreachDomain.get_or_none(db.OutreachDomain.domain == contact.domain)
                subject, body = await self._compose(contact, d)
                report.drafts.append((contact.email, subject, body))
            return report
        await self._send_next(report)
        return report

    # ---------- discovery ----------
    def targets(self) -> list[dict]:
        """Companies outside excluded countries whose jobs passed the filters, not yet looked up."""
        J = db.Job
        rows = (J.select(J.company, J.country_code, J.company_domain, J.apply_url, J.final_url, J.url, J.description,
                         J.title)
                .where(J.status != "filtered", J.company != "Unknown",
                       (J.country_code.is_null()) | (J.country_code.not_in(self.oc.exclude_countries)))
                .order_by(J.found_at.desc()).limit(3000))
        done = {d.company_key for d in db.OutreachDomain.select(db.OutreachDomain.company_key)}
        scanned_domains = {d.domain for d in db.OutreachDomain.select(db.OutreachDomain.domain)}
        targets: dict[str, dict] = {}
        for a in agencies():  # recruitment agencies first: they exist to receive CVs
            domain = domains.base_domain(a["domain"].lower().removeprefix("www."))
            key = normalize_company(a.get("name") or domain)
            if domain and domain not in scanned_domains and key not in done:
                targets[key] = {"company": a.get("name") or domain, "country": a.get("country"), "domains": [domain],
                                "roles": [], "descriptions": [], "agency": True}
        for r in rows:
            key = normalize_company(r.company)
            if not key or key in done or self._no_domain_recently(key):
                continue
            t = targets.setdefault(key, {"company": r.company, "country": r.country_code, "domains": [],
                                         "roles": [], "descriptions": []})
            t["domains"] += domains.domains_from_job(r.company_domain, [r.apply_url, r.final_url, r.url],
                                                     r.description)
            if r.title not in t["roles"]:
                t["roles"].append(r.title)
            t["descriptions"].append(r.description or "")
        return list(targets.values())

    @staticmethod
    def _no_domain_recently(key: str) -> bool:
        last = db.get_setting(f"outreach:nodomain:{key}")
        return bool(last) and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(days=NO_DOMAIN_RETRY_DAYS)

    @staticmethod
    def _search_cooling() -> bool:
        until = db.get_setting("cooldown:duckduckgo")
        return bool(until) and dt.datetime.fromisoformat(until) > db.utcnow()

    async def _discover(self, client: httpx.AsyncClient, report: OutreachReport) -> None:
        for t in self.targets()[: self.oc.domains_per_cycle]:
            key = normalize_company(t["company"])
            domain = next(iter(dict.fromkeys(t["domains"])), None)
            if not domain and self.oc.web_search and not self._search_cooling():
                try:
                    domain = await domains.search_domain(client, t["company"])
                    await asyncio.sleep(2)
                except domains.SearchBlocked as exc:
                    db.set_setting("cooldown:duckduckgo", (db.utcnow() + dt.timedelta(hours=3)).isoformat())
                    report.search_blocked = True
                    log.warning("Web search blocked (%s); pausing it for 3h", exc)
                except httpx.HTTPError as exc:
                    log.info("Web search failed for %s: %s", t["company"], exc)
            if not domain:
                db.set_setting(f"outreach:nodomain:{key}", db.utcnow().isoformat())
                continue
            if db.OutreachDomain.get_or_none(db.OutreachDomain.domain == domain):
                db.set_setting(f"outreach:nodomain:{key}", db.utcnow().isoformat())  # same site, other name
                continue
            result = await finder.scan_domain(client, domain, self.oc.named_contacts)
            found = [(e.email, e.kind, e.source_url) for e in result.emails]
            found += [(e.email, "job_post", "job posting") for e in self._job_post_emails(t["descriptions"], domain)
                      if e.email not in {f[0] for f in found}]
            db.OutreachDomain.create(domain=domain, company=t["company"], company_key=key, country=t["country"],
                                     about=result.about, roles=json.dumps(t["roles"][:5]), scanned_at=db.utcnow(),
                                     found=len(found), error=result.error, agency=t.get("agency", False))
            for address, kind, source in found:
                db.OutreachContact.insert(email=address, domain=domain, company=t["company"], country=t["country"],
                                          kind=kind, source_url=source[:500]).on_conflict_ignore().execute()
            report.scanned.append(f"{t['company']} ({domain}): {len(found)}")
            report.found += len(found)

    def _job_post_emails(self, descriptions: list[str], domain: str) -> list[finder.FoundEmail]:
        out = []
        for text in descriptions:
            for e in finder.extract(f"<p>{text}</p>", "job posting", domain, self.oc.named_contacts):
                out.append(finder.FoundEmail(e.email, "job_post" if e.kind == "named" else e.kind, e.source_url))
        return out

    # ---------- sending ----------
    def _next_contacts(self, n: int) -> list[db.OutreachContact]:
        C, D = db.OutreachContact, db.OutreachDomain
        used = {c.domain for c in C.select(C.domain).where(C.status.in_(ACTIVE))}
        blocked = {d.domain for d in D.select(D.domain).where(D.blocked == True)}  # noqa: E712
        picked, seen_domains = [], set()
        candidates = C.select().where(C.status == "new").order_by(C.found_at.asc()).limit(500)
        for c in sorted(candidates, key=lambda c: (KIND_ORDER.get(c.kind, 9), c.found_at)):
            if c.domain in used or c.domain in blocked or c.domain in seen_domains:
                continue
            if c.kind == "named" and not self.oc.named_contacts:
                continue
            if not self.in_send_window(c.country):
                continue  # wait for their morning
            picked.append(c)
            seen_domains.add(c.domain)
            if len(picked) >= n:
                break
        return picked

    def _due_followup(self) -> db.OutreachContact | None:
        if self.oc.followup_days <= 0:
            return None
        C = db.OutreachContact
        due = db.utcnow() - dt.timedelta(days=self.oc.followup_days)
        return next((c for c in C.select().where(C.status == "sent", C.sent_at <= due).order_by(C.sent_at.asc())
                     .limit(50) if self.in_send_window(c.country)), None)

    async def _compose(self, contact: db.OutreachContact, d: db.OutreachDomain | None) -> tuple[str, str]:
        years_text = self.tailor.base(None).years_text
        roles = json.loads(d.roles) if d else []
        return await composer.compose(self.llm, self.prof, contact.company, d.about if d else "", roles, years_text,
                                      self.oc.use_llm, agency=bool(d and d.agency),
                                      country=d.country if d else None)

    def in_send_window(self, country: str | None, now: dt.datetime | None = None) -> bool:
        """Cold emails land at the top of the inbox in the recipient's morning."""
        from zoneinfo import ZoneInfo

        from src.applying.orchestrator import COUNTRY_ZONES

        zone = COUNTRY_ZONES.get((country or "").upper())
        if not self.oc.send_window or not zone:
            return True
        try:
            start, end = (dt.time.fromisoformat(t.strip()) for t in self.oc.send_window.split("-"))
        except ValueError:
            return True
        local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo(zone)).time()
        return start <= local < end

    def can_send_now(self) -> tuple[bool, str]:
        if self.sent_today() >= self.oc.max_per_day:
            return False, f"daily limit {self.oc.max_per_day} reached"
        last = self.last_sent_at()
        if last and db.utcnow() - last < dt.timedelta(minutes=self.oc.min_gap_minutes):
            return False, "waiting for minimum gap"
        return True, ""

    async def _send_next(self, report: OutreachReport) -> None:
        ok, why = self.can_send_now()
        if not ok:
            report.note = why
            return
        if contact := self._due_followup():
            subject, body = composer.followup(self.prof, contact.company, contact.subject or "")
            try:
                await email_apply.send(self.secrets, contact.email, subject, body, None, contact.message_id)
            except Exception as exc:
                contact.error = str(exc)[:300]
                contact.save()
                report.note = f"follow-up failed: {exc}"
                return
            contact.status, contact.followup_at = "followed_up", db.utcnow()
            contact.save()
            report.followups.append(contact)
            await self.notifier.outreach_sent(contact, followup=True)
            return
        for contact in self._next_contacts(3):
            d = db.OutreachDomain.get_or_none(db.OutreachDomain.domain == contact.domain)
            subject, body = await self._compose(contact, d)
            try:
                message_id = await email_apply.send(self.secrets, contact.email, subject, body,
                                                    await self.default_resume())
            except smtplib.SMTPRecipientsRefused as exc:
                contact.status, contact.error = "bounced", str(exc)[:300]
                contact.save()
                report.bounced += 1
                continue  # try the next company
            except Exception as exc:
                contact.error = str(exc)[:300]
                contact.save()
                report.note = f"send failed: {exc}"
                return
            contact.status, contact.sent_at, contact.message_id = "sent", db.utcnow(), message_id
            contact.subject, contact.body = subject, body
            contact.save()
            report.sent.append(contact)
            await self.notifier.outreach_sent(contact, followup=False)
            return
        report.note = (f"{report.bounced} address(es) bounced, nothing sent this cycle" if report.bounced
                       else "no new contacts to email yet")

    # ---------- recruiter / referral email after applying ----------
    async def referral_for_job(self, job: db.Job) -> db.OutreachContact | None:
        """After applying to a strong match: email that company's *published* recruiting contact once, with the
        tailored resume. Same 15/day cap and gap as cold emails; one contact per company domain ever; never guessed
        addresses. Returns the contact emailed, or None."""
        if not db.switch_on("coldemail") or not self.secrets or not self.secrets.gmail_app_password:
            return None
        if job.relevance < self.oc.referral_min_relevance or not job.company or job.company == "Unknown":
            return None
        if not self.can_send_now()[0]:
            return None
        C, D = db.OutreachContact, db.OutreachDomain
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
            domain = next(iter(domains.domains_from_job(job.company_domain, [job.apply_url, job.final_url, job.url],
                                                        job.description or "")), None)
            if not domain and self.oc.web_search and not self._search_cooling():
                try:
                    domain = await domains.search_domain(client, job.company)
                except (domains.SearchBlocked, httpx.HTTPError):
                    domain = None
            if not domain:
                return None
            if C.select().where(C.domain == domain, C.status.in_(ACTIVE)).exists() or \
                    D.select().where(D.domain == domain, D.blocked == True).exists():  # noqa: E712
                return None  # this company was already contacted (or opted out)
            found = list(self._job_post_emails([job.description or ""], domain))
            if not found and not D.select().where(D.domain == domain).exists():
                result = await finder.scan_domain(client, domain, self.oc.named_contacts)
                found = list(result.emails)
                D.insert(domain=domain, company=job.company, company_key=normalize_company(job.company),
                         country=job.country_code, about=result.about, roles=json.dumps([job.title]),
                         scanned_at=db.utcnow(), found=len(found)).on_conflict_ignore().execute()
                for e in found:
                    C.insert(email=e.email, domain=domain, company=job.company, country=job.country_code,
                             kind=e.kind, source_url=e.source_url[:500]).on_conflict_ignore().execute()
        candidates = [e.email for e in sorted(found, key=lambda e: KIND_ORDER.get(e.kind, 9))
                      if e.kind != "general" and (e.kind != "named" or self.oc.named_contacts)]
        if not candidates:
            candidates = [c.email for c in C.select().where(C.domain == domain, C.status == "new", C.kind != "general")]
        if not candidates:
            return None
        contact = C.get_or_none(C.email == candidates[0]) or C.create(
            email=candidates[0], domain=domain, company=job.company, country=job.country_code, kind="job_post")
        subject = f"Application for {job.title} – {self.prof.name}"[:120]
        link = job.apply_url or job.url
        body = composer._finish(
            f"Dear {job.company} Recruiting Team,\n\nI have just applied for the {job.title} role ({link}) and wanted "
            f"to introduce myself directly. {self.prof.summary.strip()}\n\nIf you're the right person, I'd be grateful "
            f"if you could consider my application or pass it to the hiring manager. My resume is attached.",
            self.prof)
        resume = db.ResumeVersion.select().where(db.ResumeVersion.job == job) \
            .order_by(db.ResumeVersion.created_at.desc()).first()
        attachment = Path(resume.best_path) if resume and Path(resume.best_path).exists() else await self.default_resume()
        try:
            message_id = await email_apply.send(self.secrets, contact.email, subject, body, attachment)
        except Exception as exc:
            contact.status = "bounced" if isinstance(exc, smtplib.SMTPRecipientsRefused) else contact.status
            contact.error = str(exc)[:300]
            contact.save()
            log.info("Referral email to %s failed: %s", contact.email, exc)
            return None
        contact.status, contact.sent_at, contact.message_id = "sent", db.utcnow(), message_id
        contact.subject, contact.body, contact.kind = subject, body, contact.kind or "job_post"
        contact.save()
        log.info("Referral email sent to %s for #%s %s @ %s", contact.email, job.id, job.title, job.company)
        await self.notifier.outreach_sent(contact, followup=False)
        return contact

    # ---------- inbox ----------
    async def _check_mailbox(self, report: OutreachReport) -> None:
        C, A = db.OutreachContact, db.Application
        waiting = list(C.select().where(C.status.in_(("sent", "followed_up"))))
        talking = list(C.select().where(C.status == "replied", C.auto_reply_count < responder.MAX_AUTO_REPLIES))
        emailed_apps = A.select().where(A.method == "email", A.status == "submitted", A.confirmation.is_null(False),
                                        A.created_at >= db.utcnow() - dt.timedelta(days=60)).exists()
        if not (waiting or talking or emailed_apps):
            return
        try:
            messages = await asyncio.to_thread(mailbox.fetch, self.secrets)
        except Exception as exc:
            log.warning("Gmail inbox check failed: %s", exc)
            return
        if emailed_apps:
            await self._answer_application_replies(messages)
        if talking:  # follow-up messages in threads we already answered
            later = mailbox.classify(messages, {c.email for c in talking})
            for sender, reply in later.replies.items():
                c = next((t for t in talking if t.email == sender), None)
                if c and sender not in later.opted_out:
                    await self._auto_reply(c, sender, reply)
        if not waiting:
            return
        events = mailbox.classify(messages, {c.email for c in waiting})
        by_domain: dict[str, list[db.OutreachContact]] = {}
        for c in sorted(waiting, key=lambda w: w.sent_at or db.utcnow(), reverse=True):
            by_domain.setdefault(domains.base_domain(c.domain), []).append(c)  # most recently emailed first
        for c in waiting:
            if c.email in events.bounced:
                c.status = "bounced"
                c.save()
                report.bounced += 1
        for sender, text in events.replies.items():
            same_domain = by_domain.get(domains.base_domain(sender.rsplit("@", 1)[-1]), [])
            c = next((w for w in waiting if w.email == sender), None) or next(
                (w for w in same_domain if w.status in ("sent", "followed_up")), None)
            if not c or c.status not in ("sent", "followed_up"):
                continue
            opted = sender in events.opted_out
            c.status = "opted_out" if opted else "replied"
            c.save()
            if opted:
                _block_domain(c.domain)
            report.replies.append((c, sender, text))
            await self.notifier.outreach_reply(c, sender, text, opted)
            if not opted:
                await self._auto_reply(c, sender, text)

    # ---------- automatic answers to HR replies ----------
    @staticmethod
    def _fresh_unhandled(reply) -> bool:
        """Answer each incoming email once, and only recent ones (never old mail found on first run)."""
        mid = getattr(reply, "message_id", "")
        if not mid or db.get_setting(f"handled_reply:{mid}"):
            return False
        received = getattr(reply, "received", None)
        return received is None or db.utcnow() - received < dt.timedelta(hours=48)

    async def _respond(self, company: str, sender: str, reply, attachment_factory) -> str:
        """Classify + answer one HR email. Returns the category ("" if skipped)."""
        if not self._fresh_unhandled(reply):
            return ""
        db.set_setting(f"handled_reply:{reply.message_id}", db.utcnow().isoformat())
        category, body = await responder.classify_and_reply(self.llm, self.prof, str(reply), company)
        if body is None:
            links = responder.meeting_links(str(reply))
            head = "🎉 <b>Interview request!</b>" if category == "interview" else \
                f"⚠️ <b>HR reply needs you</b> ({escape(category)})"
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
                "📅 Book / join" if len(links) == 1 else f"📅 Link {i}", url=link)] for i, link in enumerate(links, 1)]) \
                if links else None
            await self.notifier.text(f"{head}\n🏢 {escape(company)}\n👤 {escape(sender)}\n"
                                     f"💬 {escape(str(reply)[:600])}"
                                     + ("\n\nTap the button to pick a time." if links else ""), keyboard)
            return category
        attachment = await attachment_factory() if category == "wants_info" else None
        try:
            await email_apply.send(self.secrets, sender, responder.reply_subject(reply.subject), body, attachment,
                                   reply.message_id)
        except Exception as exc:
            log.warning("Auto-reply to %s failed: %s", sender, exc)
            await self.notifier.text(f"⚠️ Could not auto-reply to {escape(company)} ({escape(sender)}): "
                                     f"{escape(str(exc)[:200])}")
            return category
        log.info("Auto-replied to %s at %s (%s)", sender, company, category)
        await self.notifier.text(f"🤖 <b>Auto-replied to HR</b> ({escape(category)})\n🏢 {escape(company)}\n"
                                 f"👤 {escape(sender)}\n💬 They wrote: {escape(str(reply)[:300])}\n"
                                 f"✉️ Sent: {escape(body[:400])}")
        return category

    async def _auto_reply(self, contact: db.OutreachContact, sender: str, reply) -> None:
        if contact.auto_reply_count >= responder.MAX_AUTO_REPLIES:
            return
        category = await self._respond(contact.company, sender, reply, self.default_resume)
        if category in responder.SAFE:
            contact.auto_reply_count += 1
            contact.save()

    async def _answer_application_replies(self, messages) -> None:
        """Replies to emailed job applications, matched by thread (In-Reply-To/References = our Message-ID)."""
        A = db.Application
        apps = list(A.select().where(A.method == "email", A.status == "submitted", A.confirmation.is_null(False),
                                     A.created_at >= db.utcnow() - dt.timedelta(days=60)))
        for msg in messages:
            refs = f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"
            app = next((a for a in apps if a.confirmation and a.confirmation.strip() in refs), None)
            if not app:
                continue
            sender = mailbox.parseaddr(str(msg.get("From", "")))[1].lower()
            reply = mailbox.Reply.from_message(msg, mailbox.reply_text(mailbox._text(msg)))
            count_key = f"autoreply_count:app:{app.id}"
            if int(db.get_setting(count_key, "0")) >= responder.MAX_AUTO_REPLIES:
                continue

            async def tailored(app=app):
                rv = app.resume
                return Path(rv.best_path) if rv and Path(rv.best_path).exists() else await self.default_resume()

            db.set_setting(f"app_replied:{app.id}", db.utcnow().isoformat())  # no follow-up needed any more
            category = await self._respond(app.company or app.job.company, sender, reply, tailored)
            if category == "interview":
                app.got_interview = True
                app.save()
            if category == "rejection":  # never re-apply to this role when it's re-posted
                db.set_setting(f"rejected:{app.job_id}", db.utcnow().isoformat())
            if category in responder.SAFE:
                db.set_setting(count_key, str(int(db.get_setting(count_key, "0")) + 1))


def opt_out(target: str) -> int:
    """Block an email address or a whole domain from outreach (Telegram /optout)."""
    target = target.strip().lower()
    domain = target.rsplit("@", 1)[-1]
    C, D = db.OutreachContact, db.OutreachDomain
    if "@" in target:
        C.insert(email=target, domain=domain, status="opted_out").on_conflict(
            conflict_target=[C.email], update={C.status: "opted_out"}).execute()
    _block_domain(domain)
    return C.update(status="opted_out").where(C.domain == domain, C.status == "new").execute()


def _block_domain(domain: str) -> None:
    D = db.OutreachDomain
    D.insert(domain=domain, blocked=True).on_conflict(conflict_target=[D.domain], update={D.blocked: True}).execute()
