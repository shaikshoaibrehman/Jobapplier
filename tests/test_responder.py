"""Automatic answers to HR replies: safe topics answered in-thread, everything else forwarded. No network."""
import asyncio
import datetime as dt
import email as email_lib

from src import db
from src.config import AppConfig, TailorCfg
from src.llm.ollama_client import LLMError
from src.outreach import campaign, mailbox, responder
from src.tailoring.tailor import ResumeTailor


class FakeLLM:
    def __init__(self, category, reply=None):
        self.category, self.reply = category, reply
        self.prompts = []

    async def json(self, system, prompt):
        self.prompts.append(prompt)
        return {"category": self.category, "reply": self.reply}


class DownLLM:
    async def json(self, *a, **k):
        raise LLMError("offline")


GOOD = "Dear Priya,\n\nThank you for the update. My notice period is 30 days and my resume is attached.\n\nBest regards,\nX"


def test_safe_categories_get_reply_with_signature(prof):
    cat, body = asyncio.run(responder.classify_and_reply(FakeLLM("wants_info", GOOD), prof, "Notice period?", "Acme"))
    assert cat == "wants_info" and body.startswith("Dear Priya") and "Best regards,\nX" not in body
    assert body.rstrip().endswith(prof.linkedin or prof.email)


def test_interview_salary_other_and_ai_down_are_not_answered(prof):
    for cat in ("interview", "salary_offer", "other"):
        assert asyncio.run(responder.classify_and_reply(FakeLLM(cat, GOOD), prof, "x", "Acme")) == (cat, None)
    assert asyncio.run(responder.classify_and_reply(DownLLM(), prof, "x", "Acme")) == ("other", None)
    assert asyncio.run(responder.classify_and_reply(FakeLLM("bogus", GOOD), prof, "x", "Acme")) == ("other", None)


def test_prompt_uses_profile_facts_only(prof):
    llm = FakeLLM("acknowledgement", GOOD)
    asyncio.run(responder.classify_and_reply(llm, prof, "Thanks, we'll review", "Acme"))
    assert prof.notice_period in llm.prompts[0] and "never invent" in llm.prompts[0]


def test_reply_subject():
    assert responder.reply_subject("Your application") == "Re: Your application"
    assert responder.reply_subject("RE: x") == "RE: x"


# ---------- inbox wiring ----------
def _msg(sender, subject, body, mid, refs=""):
    m = email_lib.message.EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = sender, subject, mid
    m["Date"] = email_lib.utils.format_datetime(dt.datetime.now(dt.timezone.utc))
    if refs:
        m["In-Reply-To"] = refs
    m.set_content(body)
    return m


class Notifier:
    def __init__(self):
        self.texts = []

    async def text(self, t, *a, **k):
        self.texts.append(t)

    async def outreach_reply(self, *a, **k):
        pass


def _outreach(prof, llm, monkeypatch, tmp_path, messages):
    cfg = AppConfig.model_validate({"outreach": {"use_llm": False, "web_search": False, "send_window": ""},
                                    "tailoring": {"generate_pdf": False}})
    o = campaign.Outreach(cfg, prof, None, llm, Notifier(), ResumeTailor(DownLLM(), prof, TailorCfg()))
    o.secrets = type("S", (), {"gmail_address": "me@gmail.com", "gmail_app_password": "abcdefghijklmnop"})()
    monkeypatch.setattr(campaign, "DEFAULT_RESUME_DIR", tmp_path)
    monkeypatch.setattr(campaign.mailbox, "fetch", lambda secrets: messages)
    sent = []

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        sent.append((to, subject, attachment, in_reply_to))
        return "<a@gmail.com>"

    monkeypatch.setattr(campaign.email_apply, "send", fake_send)
    return o, sent


def test_cold_email_reply_answered_once_in_thread(memdb, prof, monkeypatch, tmp_path):
    db.OutreachContact.create(email="hr@acme.com", domain="acme.com", company="Acme", status="sent",
                              sent_at=db.utcnow())
    msgs = [_msg("Priya <hr@acme.com>", "Re: Python Developer", "Please send your notice period.", "<in1@acme.com>")]
    o, sent = _outreach(prof, FakeLLM("wants_info", GOOD), monkeypatch, tmp_path, msgs)
    asyncio.run(o.inbox())
    assert sent[0][0] == "hr@acme.com" and sent[0][1] == "Re: Python Developer" and sent[0][3] == "<in1@acme.com>"
    assert sent[0][2] is not None  # resume attached for wants_info
    assert db.OutreachContact.get().auto_reply_count == 1
    asyncio.run(o.inbox())
    assert len(sent) == 1  # same incoming email is never answered twice


def test_interview_reply_forwarded_not_answered(memdb, prof, monkeypatch, tmp_path):
    db.OutreachContact.create(email="hr@acme.com", domain="acme.com", company="Acme", status="sent",
                              sent_at=db.utcnow())
    msgs = [_msg("hr@acme.com", "Re: hi", "Can we talk Thursday 3pm?", "<in2@acme.com>")]
    o, sent = _outreach(prof, FakeLLM("interview"), monkeypatch, tmp_path, msgs)
    asyncio.run(o.inbox())
    assert not sent and any("Interview request" in t for t in o.notifier.texts)


def test_application_email_reply_matched_by_thread(memdb, prof, monkeypatch, tmp_path):
    job = db.Job.create(source="indeed", fingerprint="j", url="u", title="Dev", company="Globex", status="email_sent")
    app = db.Application.create(job=job, method="email", status="submitted", company="Globex",
                                confirmation="<ours@gmail.com>", to_email="jobs@globex.com")
    msgs = [_msg("talent@globex.com", "Re: Application", "Could we schedule an interview?", "<in3@globex.com>",
                 refs="<ours@gmail.com>")]
    o, sent = _outreach(prof, FakeLLM("interview"), monkeypatch, tmp_path, msgs)
    asyncio.run(o.inbox())
    assert not sent and db.Application.get_by_id(app.id).got_interview


def test_old_mail_and_reply_limit(memdb, prof, monkeypatch, tmp_path):
    c = db.OutreachContact.create(email="hr@acme.com", domain="acme.com", company="Acme", status="replied",
                                  sent_at=db.utcnow(), auto_reply_count=2)
    msgs = [_msg("hr@acme.com", "Re: x", "Thanks!", "<in4@acme.com>")]
    o, sent = _outreach(prof, FakeLLM("acknowledgement", GOOD), monkeypatch, tmp_path, msgs)
    asyncio.run(o.inbox())
    assert not sent  # already answered twice in this thread
    c.auto_reply_count = 0
    c.save()
    old = mailbox.Reply("Thanks")
    old.message_id, old.received = "<old@acme.com>", db.utcnow() - dt.timedelta(days=5)
    assert not campaign.Outreach._fresh_unhandled(old)


# ---------- follow-ups to emailed applications ----------
def _follow_setup(memdb, prof, answers, monkeypatch, days_ago):
    from src.applying import orchestrator as apply_mod

    job = db.Job.create(source="indeed", fingerprint=f"f{days_ago}", url="u", title="Dev", company="Globex",
                        status="email_sent")
    app = db.Application.create(job=job, method="email", status="submitted", company="Globex",
                                confirmation="<ours@gmail.com>", to_email="jobs@globex.com", subject="Application for Dev")
    db.Application.update(created_at=db.utcnow() - dt.timedelta(days=days_ago)).where(
        db.Application.id == app.id).execute()
    secrets = type("S", (), {"gmail_address": "me@gmail.com", "gmail_app_password": "abcdefghijklmnop"})()
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, secrets, None, None)
    sent = []

    async def fake_send(secrets, to, subject, body, attachment, in_reply_to=None):
        sent.append((to, subject, in_reply_to))
        return "<f@gmail.com>"

    monkeypatch.setattr(apply_mod.email_apply, "send", fake_send)
    return orch, job, app, sent


def test_follow_up_after_8_days_once(memdb, prof, answers, monkeypatch):
    orch, job, app, sent = _follow_setup(memdb, prof, answers, monkeypatch, 8)
    assert asyncio.run(orch.follow_up_applications()) == 1
    assert sent == [("jobs@globex.com", "Re: Application for Dev", "<ours@gmail.com>")]
    assert db.Job.get_by_id(job.id).follow_up_sent
    assert asyncio.run(orch.follow_up_applications()) == 0  # never twice


def test_no_follow_up_too_early_replied_or_disabled(memdb, prof, answers, monkeypatch):
    orch, job, app, sent = _follow_setup(memdb, prof, answers, monkeypatch, 2)
    assert asyncio.run(orch.follow_up_applications()) == 0  # too early
    db.Application.update(created_at=db.utcnow() - dt.timedelta(days=8)).execute()
    db.set_setting(f"app_replied:{app.id}", "x")
    assert asyncio.run(orch.follow_up_applications()) == 0  # they replied
    db.Setting.delete().execute()
    orch.cfg.apply.follow_up_enabled = False
    assert asyncio.run(orch.follow_up_applications()) == 0 and not sent


# ---------- interview scheduling links ----------
def test_meeting_links_extracted():
    text = ("Hi! Please pick a slot: https://calendly.com/acme-recruiting/30min. Or join "
            "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0?context=x and see https://acme.com/about")
    assert responder.meeting_links(text) == ["https://calendly.com/acme-recruiting/30min",
                                             "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0?context=x"]
    assert responder.meeting_links("no links") == []


def test_interview_request_has_link_buttons(memdb, prof, monkeypatch, tmp_path):
    db.OutreachContact.create(email="hr@acme.com", domain="acme.com", company="Acme", status="sent",
                              sent_at=db.utcnow())
    msgs = [_msg("hr@acme.com", "Re: hi", "Book here: https://calendly.com/acme/interview", "<in9@acme.com>")]
    o, sent = _outreach(prof, FakeLLM("interview"), monkeypatch, tmp_path, msgs)
    keyboards = []

    async def text(t, keyboard=None):
        o.notifier.texts.append(t)
        keyboards.append(keyboard)

    o.notifier.text = text
    asyncio.run(o.inbox())
    i = next(i for i, t in enumerate(o.notifier.texts) if "Interview request" in t)
    assert keyboards[i].inline_keyboard[0][0].url == "https://calendly.com/acme/interview" and not sent
