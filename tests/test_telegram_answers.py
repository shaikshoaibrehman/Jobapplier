"""Answer failed form questions from Telegram: questions sent, reply remembered, application retried."""
import asyncio
from types import SimpleNamespace

from src import db
from src.applying import orchestrator as apply_mod
from src.applying.question_answerer import Answerer, norm_question, remember_answer
from src.config import AppConfig


def test_missing_questions_parsed_from_error():
    err = "unanswered required fields: Country*; Degree*; Country*"
    assert apply_mod.missing_questions(err) == ["Country*", "Degree*"]
    assert apply_mod.missing_questions("CAPTCHA challenge") == []


def test_remembered_answer_is_used_on_future_forms(memdb, prof, answers):
    remember_answer("Do you have experience building production-grade machine learning deployments on", "Yes")
    a = Answerer(prof, answers, None, False)
    # full label on the next form is longer than the 80-char reported version
    q = "Do you have experience building production-grade machine learning deployments on AWS or GCP?*"
    assert asyncio.run(a.answer(q, "single choice", ["Yes", "No"], True)) == "Yes"
    remember_answer("Country*", "India")
    a = Answerer(prof, answers, None, False)
    assert asyncio.run(a.answer("Country", "single choice", ["Germany", "India"], True)) == "India"
    assert norm_question("Country*") == "country"


class FakeBot:
    def __init__(self):
        self.sent, self.next_id = [], 100

    async def send_message(self, chat_id, text, **kw):
        self.next_id += 1
        self.sent.append(text)
        return SimpleNamespace(message_id=self.next_id)


def test_failed_form_sends_questions_and_reply_triggers_retry(memdb, prof, answers, monkeypatch):
    from src.telegram_bot import handlers
    from src.telegram_bot.notifier import Notifier

    bot = FakeBot()
    notifier = Notifier(bot, "1")
    job = db.Job.create(source="greenhouse", fingerprint="g", url="u", title="Backend Engineer", company="Acme",
                        status="applying")
    cfg = AppConfig.model_validate({"apply": {"ask_questions_on_telegram": True}})
    orch = apply_mod.ApplyOrchestrator(cfg, prof, answers, None, None, notifier)

    async def no_manual(*a, **k):
        pass

    monkeypatch.setattr(notifier, "manual", no_manual)
    asyncio.run(orch._manual(job, None, "greenhouse auto-apply failed", "u", dry_run=False,
                             questions=["Country*", "Most Recent Employer*"]))
    asked = list(db.AskedQuestion.select().order_by(db.AskedQuestion.message_id))
    assert [q.question for q in asked] == ["Country*", "Most Recent Employer*"]

    replies, retried = [], []

    class Msg:
        def __init__(self, text, reply_to):
            self.text, self.reply_to_message = text, SimpleNamespace(message_id=reply_to)

        async def reply_text(self, text, **kw):
            replies.append(text)

    class Agent:
        def __init__(self):
            self.notifier = notifier

        async def apply_cycle(self, force=False, job_ids=None):
            retried.append(job_ids)
            return ["#1 Acme: submitted"]

    tasks = []
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"agent": Agent()},
                                                      create_task=lambda coro: tasks.append(coro)))

    asyncio.run(handlers.on_reply(SimpleNamespace(effective_message=Msg("India", asked[0].message_id)), ctx))
    assert "1 more question" in replies[-1] and not tasks
    asyncio.run(handlers.on_reply(SimpleNamespace(effective_message=Msg("Deloitte USI", asked[1].message_id)), ctx))
    assert "Retrying" in replies[-1] and len(tasks) == 1
    assert db.Job.get_by_id(job.id).status_reason == apply_mod.RETRY_REASON
    asyncio.run(tasks[0])
    assert retried == [[job.id]]
    assert {r.question: r.answer for r in db.LearnedAnswer.select()} == {
        "country": "India", "most recent employer": "Deloitte USI"}


def test_retry_skips_company_and_failed_form_limits_and_reuses_resume(memdb, prof, answers, monkeypatch):
    from src.applying.ats_appliers import ApplyResult
    from src.applying.resolver import Resolution

    job = db.Job.create(source="greenhouse", fingerprint="r", url="u", title="T", company="Acme", relevance=0.1,
                        status="queued", status_reason=apply_mod.RETRY_REASON)
    old_resume = db.ResumeVersion.create(job=job, docx_path="old.docx")
    for i in range(3):  # company limit reached and form failed twice -> normally skipped
        db.Job.create(source="x", fingerprint=f"o{i}", url=f"o{i}", title=f"R{i}", company="Acme",
                      status="manual_pending")
        db.Application.create(job=job, method="ats", status="failed", company="Acme")

    async def fake_resolve(j):
        return Resolution("ats", "greenhouse", "https://form")

    async def must_not_tailor(*a, **k):
        raise AssertionError("retry should reuse the existing resume")

    used = []

    async def fake_browser(ats, url, answerer, resume, **kw):
        used.append(str(resume))
        return ApplyResult("submitted", confirmation="ok")

    class Notifier:
        async def applied(self, *a, **k):
            pass

    monkeypatch.setattr(apply_mod, "resolve", fake_resolve)
    monkeypatch.setattr(apply_mod, "prepare_resume", must_not_tailor)
    monkeypatch.setattr(apply_mod, "apply_in_browser", fake_browser)
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, Notifier())
    assert asyncio.run(orch.process(job)) == "submitted"
    assert used == [old_resume.best_path]


def _reply_ctx(notifier=None):
    tasks, replies = [], []
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"agent": SimpleNamespace(notifier=notifier)},
                                                      create_task=lambda coro: tasks.append(coro)))

    class Msg:
        def __init__(self, text, reply_to):
            self.text, self.reply_to_message = text, SimpleNamespace(message_id=reply_to)

        async def reply_text(self, text, **kw):
            replies.append(text)

    return ctx, tasks, replies, Msg


def test_empty_reply_does_not_overwrite_answer(memdb):
    from src.telegram_bot import handlers

    remember_answer("Country*", "India")
    job = db.Job.create(source="x", fingerprint="e", url="e", title="T", company="A", status="manual_pending")
    db.AskedQuestion.create(message_id=500, job_id=job.id, question="Country*")
    ctx, tasks, replies, Msg = _reply_ctx()
    asyncio.run(handlers.on_reply(SimpleNamespace(effective_message=Msg("   ", 500)), ctx))
    assert "empty" in replies[-1] and db.LearnedAnswer.get().answer == "India"
    assert not db.AskedQuestion.get(message_id=500).answered and not tasks


def test_no_retry_when_you_already_applied_or_rejected(memdb):
    from src.telegram_bot import handlers

    for i, status in enumerate(("manual_done", "ignored")):
        job = db.Job.create(source="x", fingerprint=f"t{i}", url=f"t{i}", title="T", company="A", status=status)
        db.AskedQuestion.create(message_id=600 + i, job_id=job.id, question="Degree*")
        ctx, tasks, replies, Msg = _reply_ctx()
        asyncio.run(handlers.on_reply(SimpleNamespace(effective_message=Msg("Bachelor's", 600 + i)), ctx))
        assert "No retry" in replies[-1] and not tasks
        assert db.Job.get_by_id(job.id).status == status  # untouched, no duplicate application


# ---------- best-guess answers for required questions ----------
def test_required_questions_get_a_guess_instead_of_manual(prof, answers):
    prof.notice_period, prof.location = "30 days", "Bangalore, India"
    a = Answerer(prof, answers, None, False, guess=True)
    run = lambda *args: asyncio.run(a.answer(*args, required=True))  # noqa: E731
    assert run("Do you have experience with Kafka?*", "single choice", ["Select...", "Yes", "No"]) == "Yes"
    assert run("Have you previously worked for us?*", "single choice", ["Yes", "No"]) == "No"
    assert run("🗓️ When can you start?*", "text", []) == "30 days"
    assert run("Pick your timezone*", "single choice", ["UTC", "IST (India)", "CET"]) == "IST (India)"
    assert run("Why do you want to join us?*", "long text", []).startswith(prof.summary.split(".")[0])
    off = Answerer(prof, answers, None, False, guess=False)
    assert asyncio.run(off.answer("Do you have experience with Kafka?*", "single choice", ["Yes", "No"], True)) is None


def test_security_code_extraction():
    import email as email_lib

    from src.outreach import mailbox

    m = email_lib.message.EmailMessage()
    m["From"], m["Subject"] = "no-reply@us.greenhouse-mail.io", "Security code for your application"
    m.set_content("Copy and paste this code into the security code field on your application: Xk92LmQa\n"
                  "Please see the code below if the field is hidden.")
    assert [c.group(1) for c in mailbox._CODE.finditer(mailbox._text(m))][0] == "Xk92LmQa"


def test_questions_not_sent_to_telegram_by_default(memdb, prof, answers):
    asked = []

    class Notifier:
        async def manual(self, *a, **k):
            pass

        async def ask_questions(self, job, questions):
            asked.append(questions)

    job = db.Job.create(source="greenhouse", fingerprint="q", url="u", title="T", company="A", status="applying")
    orch = apply_mod.ApplyOrchestrator(AppConfig(), prof, answers, None, None, Notifier())
    asyncio.run(orch._manual(job, None, "failed", "u", dry_run=False, questions=["Country*"]))
    assert asked == [] and db.Job.get_by_id(job.id).status == "manual_pending"


# ---------- cover letters ----------
def test_cover_letter_generated_and_used(memdb, prof, answers):
    from src.applying import email_apply
    from src.config import TailorCfg
    from src.tailoring.tailor import ResumeTailor

    letter = "Dear Hiring Team,\n\n" + "I build Python services with FastAPI and PostgreSQL. " * 8

    class LLM:
        model = "fake"

        async def json(self, system, prompt):
            assert "never invent" in prompt.lower() or "never invent" in system.lower()
            return {"cover_letter": letter}

    t = ResumeTailor(LLM(), prof, TailorCfg())
    assert asyncio.run(t.cover_letter("Backend Engineer", "Acme", "Python APIs", "3+ years")) == letter.strip()
    a = Answerer(prof, answers, None, False, cover_letter=letter)
    assert asyncio.run(a.answer("Cover Letter", "long text", [], False)) == letter
    assert asyncio.run(a.answer("Why do you want to join Acme?*", "long text", [], True)) == letter
    job = db.Job.create(source="x", fingerprint="c", url="u", title="Backend Engineer", company="Acme")
    subject, body = asyncio.run(email_apply.compose(None, prof, job, "3+ years", [], cover_letter=letter))
    assert body.startswith("Dear Hiring Team") and prof.name in body and "Backend Engineer" in subject


def test_cover_letter_skipped_without_ai(prof):
    from src.config import TailorCfg
    from src.llm.ollama_client import LLMError
    from src.tailoring.tailor import ResumeTailor

    class Down:
        model = "x"

        async def json(self, *a, **k):
            raise LLMError("offline")

    assert asyncio.run(ResumeTailor(Down(), prof, TailorCfg()).cover_letter("T", "C", "d", "3 years")) is None


# ---------- personal details: salary per country, nationality, passport, postcode, gender ----------
def test_personal_details_answers(prof, answers):
    prof.expected_salary_by_country = {"AE": "AED 20,000 per month", "DE": "EUR 65,000 per year"}
    prof.nationality, prof.has_valid_passport, prof.postal_code, prof.gender = "Indian", True, "560001", "Male"
    de = Answerer(prof, answers, None, False, country="DE")
    ae = Answerer(prof, answers, None, False, country="AE")
    us = Answerer(prof, answers, None, False, country="US")
    assert de.static("What are your salary expectations?") == "EUR 65,000 per year"
    assert ae.static("Expected salary*") == "AED 20,000 per month"
    assert us.static("Expected salary*") == prof.expected_salary
    assert de.static("Current salary") == "Prefer not to disclose"
    assert de.static("Nationality*") == "Indian"
    assert de.static("Do you hold a valid passport?") == "Yes"
    assert de.static("Postal code") == "560001"
    assert de.static("Gender") == "Male"
    assert de.static("Veteran status") == "Decline to self-identify"
