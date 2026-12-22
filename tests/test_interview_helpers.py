"""Referral helper, Gulf recruitment agencies in outreach, resume quality check."""
import asyncio

from src import db, referral, resume_check
from src.config import AppConfig, Role, TailorCfg
from src.outreach import campaign, composer, finder
from src.tailoring.tailor import ResumeTailor


# ---------- referral helper ----------
def test_referral_note_fits_linkedin_limit_and_links(prof):
    note = referral.note(prof, "Acme Robotics", "Senior Backend Engineer (Python) - Berlin", "3+ years")
    assert len(note) <= referral.LINKEDIN_NOTE_LIMIT and "Acme Robotics" in note
    links = referral.search_links("Acme Robotics", "Senior Backend Engineer (Python) - Berlin")
    assert "linkedin.com/search/results/people" in links["engineers"]
    assert "Backend+Engineer" in links["engineers"] and "Senior" not in links["engineers"]
    long_title = "Principal Staff Software Engineer, Distributed Systems and Machine Learning Infrastructure Platform"
    assert len(referral.note(prof, "A Very Long Company Name International Holdings", long_title, "3+ years")) <= 300


def test_manual_and_applied_messages_offer_referral_button():
    from src.telegram_bot.notifier import manual_keyboard, referral_keyboard

    data = [b.callback_data for row in manual_keyboard(7).inline_keyboard for b in row]
    assert "referral:7" in data and "applied:7" in data
    assert referral_keyboard(7).inline_keyboard[0][0].callback_data == "referral:7"


# ---------- resume quality check ----------
def test_resume_check_flags_real_problems(prof):
    prof.experience = [Role(company="Acme", title="Engineer", start="2022-01", bullets=[
        "Responsible for maintaining various services and APIs.",
        "I worked on many things across the platform and helped multiple teams with their daily needs and requests "
        "for changes and fixes and other various improvements over time as required by stakeholders.",
        "Built REST APIs serving 2M requests/day."])]
    prof.github = ""
    text = resume_check.report(resume_check.check(prof), [])
    assert "2 of 3 bullets have no number" in text
    assert "weak phrase" in text and "I/me/my" in text and "Vague word" in text and "No GitHub" in text


def test_resume_suggestions_use_placeholders_not_invented_numbers(prof):
    class FakeLLM:
        async def json(self, system, prompt):
            assert "Do NOT invent numbers" in prompt
            return {"bullets": [{"original": "Responsible for APIs", "improved": "Built APIs cutting latency [X%]"}]}

    prof.experience = [Role(company="A", title="E", start="2022-01", bullets=["Responsible for APIs"])]
    assert asyncio.run(resume_check.suggest(FakeLLM(), prof)) == [
        ("Responsible for APIs", "Built APIs cutting latency [X%]")]


# ---------- Gulf recruitment agencies ----------
class NoLLM:
    model = "none"

    async def json(self, *a, **k):
        from src.llm.ollama_client import LLMError
        raise LLMError("offline")


def test_agencies_are_outreach_targets_with_agency_email(memdb, prof, monkeypatch):
    monkeypatch.setattr(campaign, "agencies", lambda: [{"name": "Nadia Global", "domain": "www.nadia-me.com",
                                                        "country": "AE"}])

    async def fake_scan(client, domain, named_allowed, delay=1.0):
        return finder.ScanResult(emails=[finder.FoundEmail(f"cv@{domain}", "role", f"https://{domain}/contact")])

    monkeypatch.setattr(campaign.finder, "scan_domain", fake_scan)
    cfg = AppConfig.model_validate({"outreach": {"use_llm": False, "web_search": False, "send_window": ""},
                                    "tailoring": {"generate_pdf": False}})
    o = campaign.Outreach(cfg, prof, None, NoLLM(), None, ResumeTailor(NoLLM(), prof, TailorCfg()))
    report = asyncio.run(o.cycle(dry_run=True))
    assert db.OutreachDomain.get(domain="nadia-me.com").agency
    email, subject, body = report.drafts[0]
    assert email == "cv@nadia-me.com" and subject.startswith("CV:") and "Gulf" in body
    assert body.endswith(composer.OPT_OUT)
    assert asyncio.run(o.cycle(dry_run=True)).found == 0  # each agency scanned once


def test_real_agencies_file_loads():
    from src.config import agencies

    agencies.cache_clear()
    entries = agencies()
    assert entries and all(a["domain"] and a["country"] for a in entries)


def test_agency_email_names_its_country(prof):
    subject, body = composer.agency_template(prof, "Hays Germany", "3+ years", "DE")
    assert "Germany" in subject and "clients in Germany" in body
    subject, body = composer.agency_template(prof, "Cooper Fitch", "3+ years", "AE")
    assert "the Gulf" in body


def test_agency_list_covers_europe_and_singapore():
    from src.config import agencies

    agencies.cache_clear()
    countries = {a["country"] for a in agencies()}
    assert {"AE", "GB", "DE", "NL", "IE", "SG"} <= countries
