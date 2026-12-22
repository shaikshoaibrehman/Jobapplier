from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import re
from collections import Counter
import time
from dataclasses import dataclass, field

import httpx
from peewee import fn

from src import db, learning, warm
from src.ats import AUTO_ATS
from src.config import AppConfig, Profile
from src.filtering.evaluate import Evaluation, evaluate
from src.filtering.location import detect_country
from src.filtering.relevance import is_open_application, must_apply_term, title_score
from src.filtering.visa import VisaDetector
from src.models import JobListing
from src.sources import ats_boards, ats_discovery, boards, jobspy_source
from src.utils import USER_AGENT

log = logging.getLogger(__name__)


@dataclass
class SearchReport:
    found: int = 0
    new: int = 0
    queued: list[db.Job] = field(default_factory=list)
    evaluations: list[Evaluation] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    sources_ok: set[str] = field(default_factory=set)
    blocked: set[str] = field(default_factory=set)
    duplicates: int = 0
    ai_rejected: int = 0
    discovered: list[str] = field(default_factory=list)


def sync_seed_companies(seed: dict[str, list[str]]) -> None:
    if unknown := sorted(set(seed) - AUTO_ATS):
        log.warning("companies.yaml: %s not supported for polling (supported: %s)", unknown, sorted(AUTO_ATS))
    rows = [{"ats": ats, "token": t, "origin": "seed"} for ats, tokens in seed.items() if ats in AUTO_ATS for t in tokens]
    if rows:
        db.AtsCompany.insert_many(rows).on_conflict_ignore().execute()


def reactivate_companies(days: int = 7) -> int:
    """Give boards disabled after repeated failures another chance (outages end, slugs get fixed)."""
    cutoff = db.utcnow() - dt.timedelta(days=days)
    return db.AtsCompany.update(active=True, failures=0).where(
        db.AtsCompany.active == False, db.AtsCompany.last_polled < cutoff  # noqa: E712
    ).execute()


class SearchOrchestrator:
    def __init__(self, cfg: AppConfig, prof: Profile, visa: VisaDetector, screener=None, sponsor_targets=None):
        self.cfg, self.prof, self.visa, self.screener = cfg, prof, visa, screener
        self.sponsor_targets = sponsor_targets
        self.targets = (prof.target_titles or []) + cfg.search.keywords

    def title_ok(self, title: str, description: str = "") -> bool:
        """Cheap pre-filter for boards that list every job a company has (sales, HR...)."""
        if title_score(title, self.targets) >= self.cfg.search.title_min_score:
            return True
        if is_open_application(title):  # open application at a company board: applied once per company
            return True
        f = self.cfg.filters
        return must_apply_term(title, description, f.must_apply_terms, f.must_apply_requires_tech_title) is not None

    def _next_queries(self) -> list[tuple[str, str]]:
        s = self.cfg.search
        pairs = [(k, loc) for loc in s.locations for k in s.keywords]
        hot = set(learning.boosted().get("countries", []))
        if hot:  # countries that convert best are searched twice as often
            pairs += [(k, loc) for loc in s.locations if detect_country(loc) in hot for k in s.keywords]
        if not pairs:
            return []
        cursor = int(db.get_setting("jobspy_cursor", "0")) % len(pairs)
        n = min(s.queries_per_cycle, len(pairs))
        db.set_setting("jobspy_cursor", (cursor + n) % len(pairs))
        return [pairs[(cursor + i) % len(pairs)] for i in range(n)]

    async def _timed(self, name: str, query: str, coro, report: SearchReport) -> list[JobListing]:
        start = time.monotonic()
        error = None
        listings: list[JobListing] = []
        try:
            result = await coro
            listings, errs = result if isinstance(result, tuple) else (result, [])
            if errs:
                error = "; ".join(errs)
        except ats_boards.NotFound:
            error = "not found"
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
        if error:
            report.errors[f"{name}:{query}"] = error
            log.warning("Source %s (%s) error: %s", name, query, error)
        if listings or not error:
            report.sources_ok.add(name)
        db.SearchRun.create(source=name, query=query[:250], found=len(listings), error=error,
                            duration_secs=round(time.monotonic() - start, 1))
        return listings

    def sites_for(self, location: str) -> list[str]:
        s = self.cfg.search
        out = []
        for site in s.jobspy_sites:
            allowed = s.site_locations.get(site)
            if allowed and location.lower() not in {a.lower() for a in allowed}:
                continue
            until = db.get_setting(f"cooldown:{site}")
            if until and dt.datetime.fromisoformat(until) > db.utcnow():
                continue
            out.append(site)
        return out

    async def _jobspy_query(self, kw: str, loc: str, report: SearchReport):
        s = self.cfg.search
        sites = self.sites_for(loc)
        if not sites:
            return [], []
        listings, errors, blocked = await asyncio.to_thread(
            jobspy_source.fetch, sites, kw, loc, s.results_per_query, s.hours_old, s.linkedin_fetch_description)
        for site in blocked:
            until = db.utcnow() + dt.timedelta(minutes=s.blocked_cooldown_minutes)
            db.set_setting(f"cooldown:{site}", until.isoformat())
            report.blocked.add(site)
            log.warning("%s is blocking/rate-limiting us; pausing it for %d min", site, s.blocked_cooldown_minutes)
        return listings, errors

    async def _jobspy_batch(self, report: SearchReport) -> list[JobListing]:
        """Queries run one after another with a randomised pause: parallel bursts are what get IPs blocked."""
        out: list[JobListing] = []
        for i, (kw, loc) in enumerate(self._next_queries()):
            if i:
                delay = self.cfg.search.jobspy_delay_seconds
                await asyncio.sleep(random.uniform(delay * 0.5, delay * 1.5))
            out += await self._timed("jobspy", f"{kw} @ {loc}", self._jobspy_query(kw, loc, report), report)
        return out

    async def collect(self, report: SearchReport) -> list[JobListing]:
        s = self.cfg.search
        tasks = [self._jobspy_batch(report)]

        client = httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=45, follow_redirects=True)
        for name in s.boards:
            if fetcher := boards.BOARDS.get(name):
                tasks.append(self._timed(name, "", fetcher(client, s.keywords, self.title_ok), report))

        companies: list[db.AtsCompany] = []
        if s.ats_polling:
            reactivated = reactivate_companies()
            if reactivated:
                log.info("Re-enabled %d ATS boards disabled for 7+ days", reactivated)
            sem = asyncio.Semaphore(8)
            companies = list(db.AtsCompany.select().where(db.AtsCompany.active == True)  # noqa: E712
                             .order_by(db.AtsCompany.last_polled.asc()).limit(s.ats_companies_per_cycle))
            hot = [c for c in warm.boards(warm.companies()) if c.id not in {x.id for x in companies}]
            companies = hot + companies  # warm companies' boards every cycle
            for c in companies:
                tasks.append(self._timed(c.ats, c.token,
                                         ats_boards.fetch_company(client, c.ats, c.token, self.title_ok, sem), report))
        try:
            results = await asyncio.gather(*tasks)
        finally:
            await client.aclose()

        for c in companies:
            failed = report.errors.get(f"{c.ats}:{c.token}")
            c.failures = c.failures + 1 if failed else 0
            c.active = c.failures < 3
            c.last_polled = db.utcnow()
            c.save()
        return [listing for batch in results for listing in batch]

    async def run(self, dry_run: bool = False) -> SearchReport:
        report = SearchReport()
        if self.screener:
            self.screener.reset()
        listings = await self.collect(report)
        report.found = len(listings)
        # Auto-appliable (ATS) copies first, so when the same role is also on LinkedIn/Indeed the ATS one wins.
        listings.sort(key=lambda listing: listing.ats_type not in AUTO_ATS)
        seen: set[str] = set()
        seen_roles: set[str] = set()
        for listing in listings:
            if listing.ats_type in AUTO_ATS and listing.ats_token:
                db.AtsCompany.insert(ats=listing.ats_type, token=listing.ats_token, origin="discovered").on_conflict_ignore().execute()
            ev = evaluate(listing, self.cfg, self.prof, self.visa)
            if ev.fingerprint in seen or not listing.url:
                continue
            seen.add(ev.fingerprint)
            exists = db.Job.select().where((db.Job.fingerprint == ev.fingerprint) | (db.Job.url == listing.url)).exists()
            if exists:
                continue
            if ev.status == "queued":
                if ev.role_key in seen_roles:
                    ev.status, ev.reason = "filtered", "duplicate: same role found on another site this cycle"
                elif original := self._handled_role(ev.role_key):
                    ev.status, ev.reason = "filtered", f"duplicate: same role already handled as #{original.id} ({original.status})"
                if ev.status == "filtered":
                    report.duplicates += 1
                else:
                    seen_roles.add(ev.role_key)
                    if self.screener and (why := await self.screener.check(
                            listing.title, listing.company, listing.location, listing.description)):
                        ev.status, ev.reason = "filtered", f"AI screening: {why}"
                        report.ai_rejected += 1
            report.new += 1
            report.evaluations.append(ev)
            if dry_run:
                continue
            job = self._persist(ev)
            if job.status == "queued":
                report.queued.append(job)
        report.queued.sort(key=lambda j: -j.relevance)
        if not dry_run and self.cfg.search.ats_discovery_per_cycle:
            await self._discover(report)
        if not dry_run:
            db.set_setting("last_search_at", db.utcnow().isoformat())
            if report.new:
                db.set_setting("last_new_job_at", db.utcnow().isoformat())
        log.info("Search done: found=%d new=%d queued=%d ai_rejected=%d errors=%d", report.found, report.new,
                 len(report.queued), report.ai_rejected, len(report.errors))
        reasons = Counter(re.sub(r"\d[\d.,%]*", "N", e.reason or "?")[:60]
                          for e in report.evaluations if e.status == "filtered")
        if reasons:  # why new jobs were dropped, so the filters can be tuned
            log.info("Filtered this cycle: %s", "; ".join(f"{n}x {r}" for r, n in reasons.most_common(8)))
        return report

    async def _discover(self, report: SearchReport) -> None:
        """Look for the own ATS board of companies whose jobs passed the visa filter on non-ATS sites."""
        companies: dict[str, set[str]] = {}
        for ev in report.evaluations:
            passed_visa = ev.visa.status != "no" and ev.visa.confidence >= self.cfg.filters.visa_min_confidence
            if ev.listing.ats_type not in AUTO_ATS and passed_visa and ev.listing.company != "Unknown":
                companies.setdefault(ev.listing.company, set()).add(ev.listing.title)
        added: list = []
        if companies:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
                try:
                    added = await ats_discovery.discover(client, companies, self.cfg.search.ats_discovery_per_cycle)
                except Exception as exc:
                    log.warning("ATS discovery failed: %s", exc)
        report.discovered = [f"{company} ({ats})" for ats, _, company in added]
        if self.sponsor_targets:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
                try:
                    found = await self.sponsor_targets.run(client)
                except Exception as exc:
                    log.warning("Sponsor targeting failed: %s", exc)
                    found = []
            report.discovered += [f"{company} ({ats}, sponsor)" for ats, _, company in found]
        if self.cfg.search.funding_news:
            from src.sources import funding_news

            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
                try:
                    found = await funding_news.run(client)
                except Exception as exc:
                    log.warning("Funding-news targeting failed: %s", exc)
                    found = []
            report.discovered += [f"{company} ({ats}, funding)" for ats, _, company in found]

    @staticmethod
    def _handled_role(key: str) -> db.Job | None:
        """A role you were already sent, applied to, or rejected in the last 90 days is never sent again."""
        since = db.utcnow() - dt.timedelta(days=90)
        from src.applying.orchestrator import reapply_due

        last = (db.Job.select().where(db.Job.role_key == key, db.Job.status != "filtered")
                .order_by(db.Job.updated_at.desc()).first())
        if last and reapply_due(last):
            return None  # re-posted 60+ days after applying, never rejected: apply again
        return last if last and last.found_at >= since else None

    @staticmethod
    def _persist(ev: Evaluation) -> db.Job:
        L = ev.listing
        email = next(iter(L.emails), None)
        return db.Job.create(
            source=L.source, external_id=L.external_id, fingerprint=ev.fingerprint, role_key=ev.role_key, company_domain=L.company_domain, url=L.url, apply_url=L.apply_url,
            ats_type=L.ats_type, ats_token=L.ats_token, ats_job_id=L.ats_job_id, apply_email=email,
            title=L.title[:250], company=L.company[:250], location_raw=L.location[:250], country_code=ev.country,
            remote=ev.remote, description=L.description, posted_at=L.posted_at, visa_status=ev.visa.status,
            visa_confidence=ev.visa.confidence, visa_evidence=json.dumps(ev.visa.evidence), visa_type=ev.visa.visa_type,
            known_sponsor=ev.visa.known_sponsor, relevance=ev.relevance, required_years=ev.required_years,
            status=ev.status, status_reason=ev.reason,
        )


def source_counts_since(since) -> dict[str, int]:
    q = (db.Job.select(db.Job.country_code, fn.COUNT(db.Job.id).alias("n"))
         .where(db.Job.found_at >= since, db.Job.status != "filtered").group_by(db.Job.country_code))
    return {r.country_code or "??": r.n for r in q}
