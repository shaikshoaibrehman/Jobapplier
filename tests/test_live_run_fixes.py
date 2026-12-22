"""Fixes from the first live run: experience never understated, no repeated roles, blocked sites, ATS discovery."""
import asyncio
import datetime as dt
import logging

import httpx
import pandas as pd

from src import db
from src.config import AppConfig, Profile, Role, visa_patterns
from src.filtering.visa import VisaDetector
from src.models import JobListing
from src.sources import ats_discovery, jobspy_source
from src.sources.orchestrator import SearchOrchestrator
from src.tailoring import guardrails


# ---------- experience ----------
def test_experience_is_rounded_not_floored():
    two_point_nine = Profile(name="x", email="e", experience=[Role(company="A", title="T", start="2024-02")])
    assert 2.85 <= two_point_nine.years < 3
    assert two_point_nine.whole_years == 3
    assert guardrails.years_text(two_point_nine.years, None, 1)[0] == "3+ years"
    assert guardrails.years_text(two_point_nine.years, 4, 1)[0] == "4 years"
    assert guardrails.years_text(3, None, 0)[0] == "3+ years"


def test_llm_cannot_write_a_lower_experience_figure():
    out = guardrails.fix_summary_years(
        "Engineer with 3+ years of experience; 2 years of professional experience in Python and 2 years of team "
        "leadership.", "3+ years")
    assert "2 years of professional experience" not in out and out.count("3+ years") == 2
    assert "2 years of team leadership" in out  # a different, legitimate duration is left alone


def test_form_answer_years_never_below_profile(prof, answers):
    from src.applying.question_answerer import Answerer

    assert Answerer(prof, answers, None, False, years_text="2+ years").years == "3"
    assert Answerer(prof, answers, None, False, years_text="4 years").years == "4"


# ---------- duplicates ----------
def _searcher(prof, listings):
    cfg = AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"], "ats_polling": False, "boards": [],
                                               "ats_discovery_per_cycle": 0}})
    s = SearchOrchestrator(cfg, prof, VisaDetector(visa_patterns()))

    async def collect(report):
        return [listing.model_copy() for listing in listings]

    s.collect = collect
    return s


def _job(**kw):
    base = dict(source="linkedin", url="https://linkedin.com/jobs/1", title="Backend Engineer", company="Acme Ltd",
                location="Berlin, Germany", description="Python Django AWS Docker. Visa sponsorship provided.")
    return JobListing(**{**base, **kw})


def test_same_role_on_two_sites_is_sent_once_and_ats_copy_wins(memdb, prof):
    linkedin = _job(title="Backend Engineer (m/w/d)")  # different title text, same role
    ats = _job(source="greenhouse", url="https://boards.greenhouse.io/acme/jobs/1", company="Acme",
               location="Munich, Germany", ats_type="greenhouse", ats_token="acme", ats_job_id="1")
    report = asyncio.run(_searcher(prof, [linkedin, ats]).run())
    assert [j.source for j in report.queued] == ["greenhouse"] and report.duplicates == 1


def test_role_already_handled_is_never_sent_again(memdb, prof):
    asyncio.run(_searcher(prof, [_job()]).run())
    db.Job.update(status="manual_pending").execute()
    repost = _job(url="https://linkedin.com/jobs/2", title="Backend Engineer (m/f/d)", location="Hamburg, Germany")
    report = asyncio.run(_searcher(prof, [repost]).run())
    assert not report.queued and report.duplicates == 1
    assert "already handled" in db.Job.get(db.Job.url == repost.url).status_reason


def test_migration_adds_role_key_to_old_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db.init_db(path)
    db.Job.create(source="x", fingerprint="f", url="u", title="Backend Engineer", company="Acme")
    db.db.close()
    con = sqlite3.connect(path)
    con.execute("DROP INDEX IF EXISTS job_role_key")
    con.execute("ALTER TABLE job DROP COLUMN role_key")
    con.commit()
    con.close()
    db.init_db(path)
    assert db.Job.get().role_key
    db.db.close()


# ---------- blocked sites ----------
def test_jobspy_429_is_detected_and_site_cooled_down(memdb, prof, monkeypatch):
    def fake_scrape_jobs(**kwargs):
        site = kwargs["site_name"][0]
        if site == "linkedin":
            logging.getLogger("jobspy.linkedin").error("response status code 429 (blocked: use a proxy)")
            return pd.DataFrame()
        return pd.DataFrame([{"id": "1", "job_url": "https://indeed.com/1", "title": "Backend Engineer",
                              "company": "Acme", "location": "Berlin, Germany", "description": "x"}])

    import jobspy
    monkeypatch.setattr(jobspy, "scrape_jobs", fake_scrape_jobs)
    listings, errors, blocked = jobspy_source.fetch(["linkedin", "indeed"], "Backend", "Germany", 5, 72)
    assert len(listings) == 1 and blocked == {"linkedin"} and "429" in errors[0]

    s = _searcher(prof, [])
    s.cfg.search.jobspy_sites = ["linkedin", "indeed", "bayt"]
    s.cfg.search.site_locations = {"bayt": ["United Arab Emirates"]}
    assert s.sites_for("Germany") == ["linkedin", "indeed"]
    assert s.sites_for("United Arab Emirates") == ["linkedin", "indeed", "bayt"]
    db.set_setting("cooldown:linkedin", (db.utcnow() + dt.timedelta(hours=1)).isoformat())
    assert s.sites_for("Germany") == ["indeed"]


# ---------- ATS discovery ----------
def test_discovery_accepts_only_boards_that_belong_to_the_company(memdb):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "boards-api.greenhouse.io/v1/boards/acmerobotics/jobs" in url:
            return httpx.Response(200, json={"jobs": [{"title": "Backend Engineer (Python)"}]})
        if url.endswith("/v1/boards/acmerobotics"):
            return httpx.Response(200, json={"name": "Something Else"})
        if "api.lever.co/v0/postings/globex" in url:  # exists but is a different company
            return httpx.Response(200, json=[{"text": "Sales Manager"}])
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await ats_discovery.discover(
                client, {"Acme Robotics Ltd": {"Backend Engineer"}, "Globex": {"Backend Engineer"}}, 10)

    added = asyncio.run(run())
    assert added == [("greenhouse", "acmerobotics", "Acme Robotics Ltd")]  # matched on job title
    assert db.AtsCompany.get(db.AtsCompany.token == "acmerobotics").origin == "discovered"
    assert db.get_setting("probed:globex").endswith("|none")
    assert asyncio.run(run()) == []  # not probed again


def test_slug_candidates():
    assert ats_discovery.slug_candidates("Acme Robotics Ltd") == ["acmerobotics", "acme-robotics", "acme"]
    assert ats_discovery.slug_candidates("Monzo") == ["monzo"]


# ---------- Lever form answers seen failing live (Palantir) ----------
def test_language_grid_answers(prof, answers):
    from src.applying.question_answerer import Answerer

    prof.languages = ["English (Fluent)", "Hindi (Native)"]
    a = Answerer(prof, answers, None, False)
    levels = ["None", "Elementary", "Limited working", "Professional working", "Full professional", "Native or bilingual"]
    run = lambda label: asyncio.run(a.answer(label, "single choice", levels, True))  # noqa: E731
    assert run("English (ENG) ✱") == "Full professional"
    assert run("Hindi (HIN)") == "Native or bilingual"
    assert run("Spanish (SPA) ✱") == "None"
    assert run("Japanese (JPN)") == "None"


def test_lever_heavy_asterisk_label(prof, answers):
    from src.applying.question_answerer import Answerer

    assert Answerer(prof, answers, None, False).static("Current location ✱") == prof.location


def test_local_time_is_ist():
    from src.telegram_bot.notifier import local_time

    assert local_time(dt.datetime(2026, 12, 20, 12, 0)) == "20 Dec 17:30 IST"


LEVER_LIKE = """<html><body><form id="f">
  <label for="nm">Full name ✱</label><input id="nm" name="name" required>
  <label for="loc">Current location ✱</label>
  <input id="loc" name="location" required autocomplete="off">
  <input type="hidden" id="sel" name="selectedLocation">
  <ul class="dropdown-results" id="dd" style="display:none"></ul>
  <fieldset><legend>English (ENG) ✱</legend>
    <label><input type="radio" name="en" value="0" required> None</label>
    <label><input type="radio" name="en" value="4"> Full professional</label></fieldset>
  <fieldset><legend>Spanish (SPA) ✱</legend>
    <label><input type="radio" name="es" value="0" required> None</label>
    <label><input type="radio" name="es" value="4"> Full professional</label></fieldset>
  <button type="submit">Submit application</button>
</form>
<script>
  const loc = document.getElementById('loc'), dd = document.getElementById('dd'), sel = document.getElementById('sel');
  loc.addEventListener('input', () => {
    dd.innerHTML = '<li>Bengaluru, Karnataka, India</li><li>Bengaluru Rural, India</li>'; dd.style.display = 'block';
    dd.querySelectorAll('li').forEach(li => li.addEventListener('mousedown', () => {
      loc.value = li.innerText; sel.value = li.innerText; dd.style.display = 'none'; }));
  });
  loc.addEventListener('blur', () => setTimeout(() => { if (!sel.value) loc.value = ''; }, 300));
  document.getElementById('f').addEventListener('submit', e => {
    e.preventDefault();
    const en = document.querySelector('input[name=en]:checked'), es = document.querySelector('input[name=es]:checked');
    if (sel.value && en && en.value === '4' && es && es.value === '0')
      document.body.innerHTML = '<h1>Thank you for applying!</h1>';
  });
</script></body></html>"""


def test_lever_like_location_autocomplete_and_language_grid(prof, answers, tmp_path):
    import pytest
    playwright = pytest.importorskip("playwright.async_api")
    from src.applying.ats_appliers import LeverApplier
    from src.applying.question_answerer import Answerer

    prof.languages = ["English (Fluent)"]
    page_file = tmp_path / "lever.html"
    page_file.write_text(LEVER_LIKE, encoding="utf-8")

    async def run():
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            result = await LeverApplier().apply(page, page_file.as_uri(), Answerer(prof, answers, None, False),
                                                tmp_path / "r.docx", False, tmp_path / "s.png")
            await browser.close()
            return result

    result = asyncio.run(run())
    assert result.status == "submitted", result.error


# ---------- always apply to Python / AI jobs ----------
def test_python_and_ai_jobs_always_pass_and_auto_apply(prof):
    from src.filtering.evaluate import evaluate

    cfg = AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"]}})
    visa = VisaDetector(visa_patterns())
    base = dict(source="linkedin", url="u", company="Acme", location="Berlin, Germany")
    sponsor = " Visa sponsorship provided."
    cases = {
        "Data Analyst": ("SQL dashboards, some Python scripting." + sponsor, True),   # Python in description
        "AI Engineer": ("Build models." + sponsor, True),                            # AI in title
        "Account Executive": ("Sell our AI platform." + sponsor, False),             # sales job at AI company
        "Account Executive (AI)": ("Sell." + sponsor, True),                          # AI in title always counts
        "Java Developer": ("Spring, Kafka. We said hello." + sponsor, False),          # 'said' is not 'AI'
        "Python Developer": ("Python." + " Must have the right to work in Germany.", False),  # visa filter wins
    }
    for title, (desc, expected) in cases.items():
        ev = evaluate(JobListing(title=title, description=desc, **base), cfg, prof, visa)
        assert (ev.status == "queued") == expected, (title, ev.reason)
        if expected:
            assert ev.relevance >= cfg.apply.min_relevance_to_auto_apply, title


def test_board_prefilter_keeps_python_jobs_with_other_titles(prof):
    s = _searcher(prof, [])
    assert s.title_ok("Data Scientist", "We use Python and PyTorch")
    assert not s.title_ok("Office Manager", "We use Python")
    assert s.title_ok("Backend Engineer")


# ---------- queue keeps moving ----------
def test_daily_cap_defers_auto_applies_but_manual_handoffs_continue(memdb, prof, answers, monkeypatch):
    from src.applying import orchestrator as apply_mod
    from src.applying.resolver import Resolution

    cfg = AppConfig.model_validate({"apply": {"max_per_day": 1}})
    done = db.Job.create(source="greenhouse", fingerprint="d", url="d", title="T", company="Done", status="applied")
    db.Application.create(job=done, method="ats", status="submitted", company="Done")
    ats_job = db.Job.create(source="greenhouse", fingerprint="a", url="a", title="T", company="A",
                            ats_type="greenhouse", relevance=0.9)
    li_job = db.Job.create(source="linkedin", fingerprint="b", url="b", title="T", company="B", relevance=0.9)

    async def fake_resolve(job):
        return Resolution("ats", "greenhouse", "u") if job.id == ats_job.id else Resolution("manual", "linkedin", "u")

    handed = []

    async def fake_manual(self, job, resume, reason, url, screenshot=None, *, dry_run):
        handed.append(job.id)
        return "manual"

    async def fake_prepare(job, tailor, pdf):
        return None

    monkeypatch.setattr(apply_mod, "resolve", fake_resolve)
    monkeypatch.setattr(apply_mod, "prepare_resume", fake_prepare)
    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "_manual", fake_manual)
    orch = apply_mod.ApplyOrchestrator(cfg, prof, answers, None, None, None)
    asyncio.run(orch.run_cycle())
    assert db.Job.get_by_id(ats_job.id).status == "deferred"
    assert handed == [li_job.id]  # manual handoff still sent despite the cap


# ---------- memory survives restarts / updates ----------
def test_legacy_database_is_copied_to_new_location(tmp_path):
    from src.config import migrate_legacy_data

    legacy, target = tmp_path / "code" / "data", tmp_path / "home" / ".jobapplier"
    db.init_db(legacy / "jobs.db")
    db.Job.create(source="x", fingerprint="f", url="u", title="T", company="A", status="applied")
    db.db.close()
    assert migrate_legacy_data(legacy, target)
    db.init_db(target / "jobs.db")
    assert db.Job.get().status == "applied"
    db.db.close()
    assert not migrate_legacy_data(legacy, target)  # only once, never overwrites


def test_role_already_handled_is_not_processed_again(memdb, prof, answers):
    from src.applying import orchestrator as apply_mod

    db.Job.create(source="linkedin", fingerprint="a", url="a", title="Python Developer", company="Acme",
                  role_key="k", status="manual_pending")
    again = db.Job.create(source="indeed", fingerprint="b", url="b", title="Python Developer", company="Acme",
                          role_key="k", status="queued")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert asyncio.run(orch.process(again)).startswith("skipped (already handled")
    assert db.Job.get_by_id(again.id).status == "filtered"


# ---------- one company must not dominate ----------
def test_batch_takes_one_job_per_company_and_caps_company(memdb, prof, answers, monkeypatch):
    from src.applying import orchestrator as apply_mod

    for i in range(6):
        db.Job.create(source="lever", fingerprint=f"p{i}", url=f"p{i}", title=f"Role {i}", company="Palantir",
                      ats_type="lever", relevance=0.9)
    db.Job.create(source="lever", fingerprint="w", url="w", title="Dev", company="Wise", relevance=0.5)
    seen = []

    async def fake_process(self, job, dry_run=False, capped=False, **kw):
        seen.append(job.company)
        return "ok"

    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "process", fake_process)
    cfg = AppConfig.model_validate({"apply": {"batch_size": 5}})
    asyncio.run(apply_mod.ApplyOrchestrator(cfg, prof, answers, None, None, None).run_cycle())
    assert seen == ["Palantir", "Wise"]


def test_company_limit_counts_manual_handoffs(memdb, prof, answers):
    from src.applying import orchestrator as apply_mod

    for i in range(3):
        db.Job.create(source="lever", fingerprint=f"h{i}", url=f"h{i}", title=f"R{i}", company="Palantir",
                      status="manual_pending")
    job = db.Job.create(source="lever", fingerprint="n", url="n", title="New", company="palantir", status="queued")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert asyncio.run(orch.process(job)) == "skipped (company limit)"
    assert "already handled" in db.Job.get_by_id(job.id).status_reason


def test_repeatedly_failing_form_is_skipped(memdb, prof, answers):
    from src.applying import orchestrator as apply_mod

    job = db.Job.create(source="ashby", fingerprint="o", url="o", title="T", company="OpenAI")
    for _ in range(2):
        db.Application.create(job=job, method="ats", status="failed", company="OpenAI")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert orch._form_keeps_failing("openai") and not orch._form_keeps_failing("Wise")


def test_apply_order_ats_then_fresh_then_older(memdb, prof, answers, monkeypatch):
    import datetime as dt

    from src.applying import orchestrator as apply_mod

    now = db.utcnow()
    db.Job.create(source="indeed", fingerprint="o", url="o", title="T", company="Old", relevance=0.9,
                  posted_at=now - dt.timedelta(days=10))
    db.Job.create(source="indeed", fingerprint="f", url="f", title="T", company="Fresh", relevance=0.5,
                  posted_at=now - dt.timedelta(hours=20))
    db.Job.create(source="greenhouse", fingerprint="a", url="a", title="T", company="Ats", relevance=0.4,
                  ats_type="greenhouse", posted_at=now - dt.timedelta(days=20))
    seen = []

    async def fake_process(self, job, dry_run=False, capped=False, **kw):
        seen.append(job.company)
        return "ok"

    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "process", fake_process)
    asyncio.run(apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None).run_cycle())
    assert seen == ["Ats", "Fresh", "Old"]


# ---------- remote boost + per-country apply windows ----------
def test_remote_jobs_get_relevance_boost(prof):
    from src.config import visa_patterns
    from src.filtering.evaluate import evaluate
    from src.filtering.visa import VisaDetector
    from src.models import JobListing

    cfg = AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"]}})
    visa = VisaDetector(visa_patterns())
    base = dict(source="lever", title="Backend Engineer", company="A", location="Berlin, Germany",
                description="Django REST APIs, PostgreSQL. Visa sponsorship available.")
    onsite = evaluate(JobListing(url="u1", **base), cfg, prof, visa).relevance
    remote = evaluate(JobListing(url="u2", remote=True, **base), cfg, prof, visa).relevance
    assert abs(remote - min(1.0, onsite + 0.08)) < 1e-6


def test_apply_window_per_country(memdb, prof, answers):
    import datetime as dt

    from src.applying import orchestrator as apply_mod

    cfg = AppConfig.model_validate({"apply": {"apply_windows": {"DE": "08:00-11:00", "default": ""}}})
    orch = apply_mod.ApplyOrchestrator(cfg, prof, answers, None, None, None)
    de = db.Job.create(source="personio", fingerprint="w1", url="w1", title="T", company="A", country_code="DE")
    ae = db.Job.create(source="lever", fingerprint="w2", url="w2", title="T", company="B", country_code="AE")
    utc = dt.timezone.utc
    assert orch.in_apply_window(de, dt.datetime(2026, 12, 22, 8, 30, tzinfo=utc))  # 09:30 Berlin
    assert not orch.in_apply_window(de, dt.datetime(2026, 12, 22, 14, 0, tzinfo=utc))  # 15:00 Berlin
    assert orch.in_apply_window(ae, dt.datetime(2026, 12, 22, 14, 0, tzinfo=utc))  # default: no window


def test_extra_no_sponsorship_phrases():
    from src.config import visa_patterns
    from src.filtering.visa import VisaDetector

    visa = VisaDetector(visa_patterns())
    for text in ("Applicants must hold an EU passport.", "Candidates must already have the right to work in the UK.",
                 "A valid work permit is required for this role.", "We do not offer visa sponsorship."):
        assert visa.detect(text.lower(), "DE", "Acme").status == "no", text


def test_new_countries_detected_and_visa_phrases():
    from src.config import visa_patterns
    from src.filtering.location import detect_country
    from src.filtering.visa import VisaDetector

    assert [detect_country(x) for x in ("Vilnius, Lithuania", "Sliema, Malta", "Limassol, Cyprus", "Tallinn")] == \
        ["LT", "MT", "CY", "EE"]
    visa = VisaDetector(visa_patterns())
    assert visa.detect("we support the key employee initiative application", "MT", "Acme").status != "no"


def test_open_application_kept_and_applied_once(memdb, prof, answers):
    from src.applying import orchestrator as apply_mod
    from src.config import visa_patterns
    from src.filtering.evaluate import evaluate
    from src.filtering.relevance import is_open_application
    from src.filtering.visa import VisaDetector
    from src.models import JobListing

    assert is_open_application("Open Application - Engineering") and not is_open_application("Backend Engineer")
    cfg = AppConfig.model_validate({"search": {"keywords": ["Python Developer"]}})
    job = JobListing(source="greenhouse", url="u", title="General Application", company="Acme", ats_type="greenhouse",
                     location="Berlin, Germany", description="We sponsor visas for great engineers.")
    assert evaluate(job, cfg, prof, VisaDetector(visa_patterns())).status == "queued"

    done = db.Job.create(source="greenhouse", fingerprint="d", url="d", title="Backend Engineer", company="Acme",
                         status="applied")
    db.Application.create(job=done, method="ats", status="submitted", company="Acme")
    open_job = db.Job.create(source="greenhouse", fingerprint="o", url="o", title="Open Application", company="Acme")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert asyncio.run(orch.process(open_job)).startswith("skipped (open application")
