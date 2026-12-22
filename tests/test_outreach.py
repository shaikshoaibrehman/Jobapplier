"""Cold outreach: domain lookup, email finding/classification, caps, follow-ups, inbox events. No network."""
import asyncio
import datetime as dt
import email as email_lib
import json
import smtplib

import httpx
import pytest

from src import db
from src.config import AppConfig, TailorCfg
from src.outreach import campaign, composer, domains, finder, mailbox
from src.tailoring.tailor import ResumeTailor


@pytest.fixture(autouse=True)
def no_agencies(monkeypatch):
    """These tests are about company targets; agencies are tested in test_interview_helpers.py."""
    monkeypatch.setattr(campaign, "agencies", lambda: [])


class FakeNotifier:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return record


class NoLLM:
    model = "none"

    async def json(self, *a, **k):
        from src.llm.ollama_client import LLMError
        raise LLMError("offline")


def _outreach(prof, **overrides):
    cfg = AppConfig.model_validate({"outreach": {"use_llm": False, "web_search": False, "send_window": "", **overrides},
                                    "tailoring": {"generate_pdf": False}})
    notifier = FakeNotifier()
    return campaign.Outreach(cfg, prof, None, NoLLM(), notifier, ResumeTailor(NoLLM(), prof, cfg.tailoring)), notifier


# ---------- domains ----------
def test_base_domain_and_company_hosts():
    assert domains.base_domain("careers.acme.co.uk") == "acme.co.uk"
    assert domains.base_domain("jobs.acme.com") == "acme.com"
    assert not domains.is_company_host("boards.greenhouse.io")
    assert not domains.is_company_host("gmail.com")
    assert domains.domains_from_job(None, ["https://www.linkedin.com/jobs/1", "https://careers.acme.de/x"],
                                    "Apply to hr@acme.de or mike@gmail.com") == ["acme.de"]


def test_search_domain_validates_company_name():
    html = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.linkedin.com%2Fcompany%2Facme">x</a>'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.wrongco.com%2F">y</a>'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fcareers.acme-robotics.com%2F">z</a>')

    async def run(body, status=200):
        transport = httpx.MockTransport(lambda r: httpx.Response(status, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            return await domains.search_domain(client, "Acme Robotics GmbH")

    assert asyncio.run(run(html)) == "acme-robotics.com"
    with pytest.raises(domains.SearchBlocked):
        asyncio.run(run("anomaly", 202))


# ---------- finder ----------
PAGE = """<html><head><meta name="description" content="Acme builds robots."></head><body>
<a href="/careers">Careers</a>
<p>Questions? privacy@acme.com. Send your CV to careers@acme.com.</p>
<p>Our talent team: <a href="mailto:priya.s@acme.com">Priya S, Talent Partner</a></p>
<p>Press: jane.doe@acme.com</p><p>Partner: bob@otherco.com</p><p>hello [at] acme [dot] com</p>
</body></html>"""


def test_extract_classifies_emails():
    found = {e.email: e.kind for e in finder.extract(PAGE, "https://acme.com", "acme.com", named_allowed=True)}
    assert found == {"careers@acme.com": "role", "priya.s@acme.com": "named", "hello@acme.com": "general"}
    assert "priya.s@acme.com" not in {e.email for e in finder.extract(PAGE, "u", "acme.com", named_allowed=False)}


def test_scan_domain_follows_careers_link():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(200, html=PAGE.replace("careers@acme.com", ""))
        if request.url.path == "/careers":
            return httpx.Response(200, html="<p>Apply: jobs@acme.com</p>")
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await finder.scan_domain(client, "acme.com", True, delay=0)

    result = asyncio.run(run())
    assert result.about == "Acme builds robots."
    assert [e.email for e in result.emails][0] == "jobs@acme.com"  # role addresses first


# ---------- campaign ----------
def _contact(email, domain="acme.com", status="new", kind="role", **kw):
    return db.OutreachContact.create(email=email, domain=domain, company=domain.split(".")[0].title(),
                                     status=status, kind=kind, **kw)


def test_one_email_per_domain_best_kind_first_and_blocked_skipped(memdb, prof):
    o, _ = _outreach(prof)
    _contact("hello@acme.com", kind="general")
    _contact("careers@acme.com", kind="role")
    _contact("jobs@globex.com", domain="globex.com")
    _contact("hr@initech.com", domain="initech.com")
    _contact("cv@initech.com", domain="initech.com", status="sent", sent_at=db.utcnow())
    db.OutreachDomain.create(domain="globex.com", blocked=True)
    assert [c.email for c in o._next_contacts(10)] == ["careers@acme.com"]


def test_send_respects_cap_gap_and_records(memdb, prof, monkeypatch, tmp_path):
    o, notifier = _outreach(prof, max_per_day=2, min_gap_minutes=20)
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)
    sent = []

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        sent.append((to, attachment, in_reply_to))
        return f"<{len(sent)}@gmail.com>"

    monkeypatch.setattr(campaign.email_apply, "send", fake_send)
    _contact("careers@acme.com")
    _contact("jobs@globex.com", domain="globex.com")
    report = campaign.OutreachReport()
    asyncio.run(o._send_next(report))
    assert len(sent) == 1 and sent[0][1].exists() and composer.OPT_OUT in report.sent[0].body
    asyncio.run(o._send_next(campaign.OutreachReport()))
    assert len(sent) == 1  # minimum gap
    db.OutreachContact.update(sent_at=db.utcnow() - dt.timedelta(hours=1)).where(db.OutreachContact.status == "sent").execute()
    asyncio.run(o._send_next(campaign.OutreachReport()))
    assert len(sent) == 2
    db.OutreachContact.update(sent_at=db.utcnow() - dt.timedelta(hours=1)).where(db.OutreachContact.status == "sent").execute()
    _contact("hr@initech.com", domain="initech.com")
    r = campaign.OutreachReport()
    asyncio.run(o._send_next(r))
    assert len(sent) == 2 and "daily limit" in r.note
    assert [c[0] for c in notifier.calls].count("outreach_sent") == 2


def test_followup_after_7_days_in_same_thread(memdb, prof, monkeypatch):
    o, _ = _outreach(prof)
    calls = []

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        calls.append((to, subject, attachment, in_reply_to))
        return "<f@gmail.com>"

    monkeypatch.setattr(campaign.email_apply, "send", fake_send)
    _contact("careers@acme.com", status="sent", subject="Python Developer – Asha", message_id="<orig@gmail.com>",
             sent_at=db.utcnow() - dt.timedelta(days=3))
    assert o._due_followup() is None
    db.OutreachContact.update(sent_at=db.utcnow() - dt.timedelta(days=8)).execute()
    asyncio.run(o._send_next(campaign.OutreachReport()))
    to, subject, attachment, in_reply_to = calls[0]
    assert subject.startswith("Re: ") and attachment is None and in_reply_to == "<orig@gmail.com>"
    assert db.OutreachContact.get().status == "followed_up"


def test_recipient_refused_marks_bounced_and_tries_next(memdb, prof, monkeypatch, tmp_path):
    o, _ = _outreach(prof)
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        if to == "careers@acme.com":
            raise smtplib.SMTPRecipientsRefused({to: (550, b"no such user")})
        return "<ok@gmail.com>"

    monkeypatch.setattr(campaign.email_apply, "send", fake_send)
    _contact("careers@acme.com")
    _contact("jobs@globex.com", domain="globex.com")
    asyncio.run(o._send_next(campaign.OutreachReport()))
    assert db.OutreachContact.get(email="careers@acme.com").status == "bounced"
    assert db.OutreachContact.get(email="jobs@globex.com").status == "sent"


def test_discover_uses_job_domains_and_skips_india(memdb, prof, monkeypatch):
    o, _ = _outreach(prof)
    db.Job.create(source="indeed", fingerprint="1", url="https://indeed.com/1", title="Python Developer",
                  company="Acme Ltd", country_code="DE", status="manual_pending", company_domain="acme.com",
                  description="")
    db.Job.create(source="indeed", fingerprint="2", url="https://indeed.com/2", title="Dev", company="Desi Corp",
                  country_code="IN", status="queued", company_domain="desi.in")

    async def fake_scan(client, domain, named_allowed, delay=1.0):
        return finder.ScanResult(emails=[finder.FoundEmail(f"careers@{domain}", "role", f"https://{domain}")],
                                 about="Acme builds robots.")

    monkeypatch.setattr(campaign.finder, "scan_domain", fake_scan)
    report = asyncio.run(o.cycle(dry_run=True))
    assert report.found == 1 and db.OutreachContact.get().email == "careers@acme.com"
    d = db.OutreachDomain.get()
    assert json.loads(d.roles) == ["Python Developer"] and d.country == "DE"
    assert report.drafts and report.drafts[0][0] == "careers@acme.com" and "Acme" in report.drafts[0][2]
    assert asyncio.run(o.cycle(dry_run=True)).found == 0  # not scanned twice


def test_opt_out_blocks_domain(memdb):
    _contact("careers@acme.com")
    campaign.opt_out("acme.com")
    assert db.OutreachDomain.get(domain="acme.com").blocked
    assert db.OutreachContact.get().status == "opted_out"


# ---------- inbox ----------
def _msg(sender, subject, body):
    m = email_lib.message.EmailMessage()
    m["From"], m["Subject"] = sender, subject
    m.set_content(body)
    return m


def test_mailbox_classifies_bounces_replies_and_opt_outs():
    sent = {"careers@acme.com", "jobs@globex.com", "hr@initech.com"}
    events = mailbox.classify([
        _msg("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification",
             "Address not found: jobs@globex.com"),
        _msg("Priya <priya@acme.com>", "Re: Python Developer", "Thanks! Can we talk Monday?\n> old text"),
        _msg("hr@initech.com", "Re: hello", "No thanks, please remove me."),
        _msg("friend@gmail.com", "hi", "unrelated"),
    ], sent)
    assert events.bounced == {"jobs@globex.com"}
    assert set(events.replies) == {"priya@acme.com", "hr@initech.com"} and events.opted_out == {"hr@initech.com"}
    assert "old text" not in events.replies["priya@acme.com"]


def test_check_mailbox_updates_statuses_and_notifies(memdb, prof, monkeypatch):
    o, notifier = _outreach(prof)
    o.secrets = type("S", (), {"gmail_address": "me@gmail.com", "gmail_app_password": "x"})()
    _contact("careers@acme.com", status="sent", sent_at=db.utcnow())
    _contact("hr@initech.com", domain="initech.com", status="sent", sent_at=db.utcnow())
    monkeypatch.setattr(campaign.mailbox, "fetch", lambda secrets: [
        _msg("priya@acme.com", "Re: x", "Let's talk"), _msg("hr@initech.com", "Re: x", "no")])
    asyncio.run(o._check_mailbox(campaign.OutreachReport()))
    assert db.OutreachContact.get(email="careers@acme.com").status == "replied"
    assert db.OutreachContact.get(email="hr@initech.com").status == "opted_out"
    assert db.OutreachDomain.get(domain="initech.com").blocked
    assert [c[0] for c in notifier.calls].count("outreach_reply") == 2


def test_composer_template_has_visa_note_and_opt_out(prof):
    prof.visa_note = "I need visa sponsorship."
    subject, body = asyncio.run(composer.compose(NoLLM(), prof, "Acme", "", ["Python Developer"], "3+ years", True))
    assert "Python Developer" in subject and "I need visa sponsorship." in body and body.endswith(composer.OPT_OUT)


def test_default_resume_rebuilt_when_missing(memdb, prof, monkeypatch, tmp_path):
    o, _ = _outreach(prof)
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)
    path = asyncio.run(o.default_resume())
    assert path.exists() and path.suffix == ".docx" and TailorCfg  # noqa: B015


# ---------- Telegram on/off switches ----------
def test_switch_defaults_and_persist(memdb):
    assert not db.switch_on("coldemail") and db.switch_on("applyemail")  # cold emails off until turned on
    db.set_switch("coldemail", True)
    assert db.switch_on("coldemail")
    db.set_switch("coldemail", False)
    assert not db.switch_on("coldemail") and db.switch_on("applyemail")


def test_coldemail_off_skips_outreach_cycle(memdb, prof):
    from src.agent import Agent

    agent = Agent.__new__(Agent)
    agent.outreach_lock = asyncio.Lock()
    ran = []

    class FakeOutreach:
        async def cycle(self, dry_run=False):
            ran.append(1)
            return campaign.OutreachReport()

        async def inbox(self):
            ran.append("inbox")
            return campaign.OutreachReport()

    agent.outreach = FakeOutreach()
    db.set_switch("coldemail", False)
    assert asyncio.run(agent.outreach_cycle()) is None and ran == ["inbox"]  # inbox still read
    db.set_switch("coldemail", True)
    asyncio.run(agent.outreach_cycle())
    assert ran == ["inbox", 1]


def test_applyemail_off_hands_email_jobs_to_you(memdb, prof, answers, monkeypatch):
    from src.applying import orchestrator as apply_mod
    from src.applying.resolver import Resolution

    job = db.Job.create(source="linkedin", fingerprint="e", url="u", title="T", company="Acme", relevance=0.9)

    async def fake_resolve(j):
        return Resolution("email", email="hr@acme.com", url="u")

    async def fake_prepare(j, tailor, pdf):
        return None

    reasons = []

    async def fake_manual(self, j, resume, reason, url, screenshot=None, *, dry_run):
        reasons.append(reason)
        return "manual"

    monkeypatch.setattr(apply_mod, "resolve", fake_resolve)
    monkeypatch.setattr(apply_mod, "prepare_resume", fake_prepare)
    monkeypatch.setattr(apply_mod.ApplyOrchestrator, "_manual", fake_manual)
    db.set_switch("applyemail", False)
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, None)
    assert asyncio.run(orch.process(job)) == "manual"
    assert "hr@acme.com" in reasons[0] and "/applyemail on" in reasons[0]


# ---------- review round 7 ----------
def test_recipient_refused_is_not_retried_on_other_port(monkeypatch, tmp_path):
    from src.applying import email_apply
    from src.config import Secrets

    tried = []

    def refused(secrets, msg, port):
        tried.append(port)
        raise smtplib.SMTPRecipientsRefused({"x@acme.com": (550, b"no such user")})

    monkeypatch.setattr(email_apply, "_smtp_send", refused)
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        email_apply._send(Secrets(gmail_address="me@gmail.com", gmail_app_password="x"), "x@acme.com", "s", "b", None)
    assert tried == [587]


def test_default_resume_does_not_block_event_loop(memdb, prof, monkeypatch, tmp_path):
    import threading

    o, _ = _outreach(prof)
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)
    main_thread = threading.get_ident()
    threads = []
    original = campaign.docx_builder.build

    def build(*a, **k):
        threads.append(threading.get_ident())
        return original(*a, **k)

    monkeypatch.setattr(campaign.docx_builder, "build", build)
    asyncio.run(o.default_resume())
    assert threads and threads[0] != main_thread


def test_bounce_burst_reported(memdb, prof, monkeypatch, tmp_path):
    o, _ = _outreach(prof)
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)

    async def refused(secrets, to, subject, body, attachment, in_reply_to=None):
        raise smtplib.SMTPRecipientsRefused({to: (550, b"no")})

    monkeypatch.setattr(campaign.email_apply, "send", refused)
    for name in ("acme", "globex", "initech"):
        _contact(f"careers@{name}.com", domain=f"{name}.com")
    report = campaign.OutreachReport()
    asyncio.run(o._send_next(report))
    assert report.bounced == 3 and "3 address(es) bounced" in report.note


def test_any_missing_column_is_added_to_old_database(tmp_path):
    """Covers the reviewer's worry about final_url: a DB missing any model column upgrades itself."""
    import sqlite3

    path = tmp_path / "old.db"
    db.init_db(path)
    db.db.close()
    con = sqlite3.connect(path)
    for col in ("final_url", "company_domain", "role_key"):
        con.execute(f"DROP INDEX IF EXISTS job_{col}")
        con.execute(f"ALTER TABLE job DROP COLUMN {col}")
    con.execute("ALTER TABLE outreachcontact DROP COLUMN followup_at")
    con.commit()
    con.close()
    db.init_db(path)
    job = db.Job.create(source="x", fingerprint="f", url="u", title="T", company="A", final_url="https://x")
    assert db.Job.get_by_id(job.id).final_url == "https://x"
    db.OutreachContact.create(email="a@b.com", domain="b.com", followup_at=db.utcnow())
    db.db.close()


def test_nullable_column_handles_foreign_keys():
    from peewee import CharField, ForeignKeyField, IntegerField

    fk = db.nullable_column(ForeignKeyField(db.Job))
    assert isinstance(fk, IntegerField) and fk.null
    assert isinstance(db.nullable_column(CharField()), CharField)

    class NeedsArgs(CharField):
        def __init__(self, required, **kw):
            super().__init__(**kw)

    assert db.nullable_column(NeedsArgs("x")) is None


# ---------- recruiter / referral email after applying ----------
def _referral_setup(memdb, prof, monkeypatch, tmp_path, **cfg):
    o, notifier = _outreach(prof, **cfg)
    o.secrets = type("S", (), {"gmail_address": "me@gmail.com", "gmail_app_password": "abcdefghijklmnop"})()
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)
    db.set_switch("coldemail", True)
    sent = []

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        sent.append((to, subject, body))
        return "<r@gmail.com>"

    monkeypatch.setattr(campaign.email_apply, "send", fake_send)
    job = db.Job.create(source="greenhouse", fingerprint="r", url="https://boards.greenhouse.io/acme/jobs/1",
                        apply_url="https://careers.acme.com/apply/1", title="Backend Engineer", company="Acme",
                        relevance=0.8, status="applied", description="Questions? Contact recruiting@acme.com")
    return o, notifier, sent, job


def test_referral_email_sent_once_per_company(memdb, prof, monkeypatch, tmp_path):
    o, notifier, sent, job = _referral_setup(memdb, prof, monkeypatch, tmp_path)
    contact = asyncio.run(o.referral_for_job(job))
    assert contact and contact.status == "sent" and sent[0][0] == "recruiting@acme.com"
    assert sent[0][1] == "Application for Backend Engineer – Asha Kumar" and composer.OPT_OUT in sent[0][2]
    db.OutreachContact.update(sent_at=db.utcnow() - dt.timedelta(hours=2)).execute()
    assert asyncio.run(o.referral_for_job(job)) is None and len(sent) == 1  # never twice per company


def test_referral_respects_cap_relevance_and_switch(memdb, prof, monkeypatch, tmp_path):
    o, _, sent, job = _referral_setup(memdb, prof, monkeypatch, tmp_path, max_per_day=0)
    assert asyncio.run(o.referral_for_job(job)) is None  # daily cap
    o.oc.max_per_day = 15
    job.relevance = 0.4
    assert asyncio.run(o.referral_for_job(job)) is None  # weak match
    job.relevance = 0.9
    db.set_switch("coldemail", False)
    assert asyncio.run(o.referral_for_job(job)) is None and not sent


def test_cold_email_waits_for_recipient_morning(memdb, prof):
    o, _ = _outreach(prof, send_window="09:00-11:30")
    utc = dt.timezone.utc
    assert o.in_send_window("DE", dt.datetime(2026, 12, 22, 9, 0, tzinfo=utc))  # 10:00 Berlin
    assert not o.in_send_window("DE", dt.datetime(2026, 12, 22, 16, 0, tzinfo=utc))  # 17:00 Berlin
    assert o.in_send_window(None) and o.in_send_window("ZZ")  # unknown country: any time
    o.oc.send_window = ""
    assert o.in_send_window("DE", dt.datetime(2026, 12, 22, 16, 0, tzinfo=utc))
