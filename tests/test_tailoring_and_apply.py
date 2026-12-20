import asyncio
from types import SimpleNamespace

from docx import Document

from src.applying.email_apply import detect_apply_email
from src.applying.question_answerer import Answerer, best_option
from src.applying.resolver import resolve
from src.config import TailorCfg
from src.llm.ollama_client import LLMError
from src.tailoring import docx_builder, guardrails
from src.tailoring.tailor import ResumeTailor


class FakeLLM:
    model = "fake"

    def __init__(self, responses):
        self.responses = list(responses)

    async def json(self, system, prompt):
        if not self.responses:
            raise LLMError("no more")
        return self.responses.pop(0)


def test_years_text():
    assert guardrails.years_text(3.0, 4, 1)[0] == "4 years"
    assert guardrails.years_text(3.0, 4, 0)[0] == "3+ years"
    assert guardrails.years_text(3.0, 6, 1)[0] == "3+ years"
    assert guardrails.years_text(3.4, None, 1)[0] == "3+ years"


def test_sanitize(prof):
    skills, rejected = guardrails.sanitize_skills(["Kafka", "Rust", "python"], prof, 20)
    assert skills[:2] == ["Kafka", "Python"] and "Rust" in rejected
    bullets, dropped = guardrails.sanitize_bullets(
        ["Built REST APIs serving 2M requests/day", "Improved latency by 75%", "Cut AWS costs by 30%"],
        prof.experience[0].bullets)
    assert len(bullets) == 2 and dropped == ["Improved latency by 75%"]
    assert guardrails.fix_summary_years("Engineer with 5+ years of exp", "4 years") == "Engineer with 4 years of exp"


def test_tailor_with_fake_llm(prof, tmp_path):
    llm = FakeLLM([
        {"required_skills": ["Python", "Kafka"], "keywords": ["Kafka"]},
        {"summary": "Backend engineer with 3 years of Python and Kafka.", "skills": ["Kafka", "Python", "Golang"],
         "experience": [{"index": 0, "bullets": ["Built Kafka-backed Django REST APIs serving 2M requests/day.",
                                                 "Reduced AWS spend 30% by containerising with Docker."]}],
         "keywords_added": ["Kafka"]},
    ])
    t = asyncio.run(ResumeTailor(llm, prof, TailorCfg(experience_round_up=1)).tailor("Backend Engineer", "Acme", "JD", 4))
    assert t.used_llm and "4 years" in t.summary and "Golang" not in t.skills
    assert t.experience_adjustment["rule"] == "round_up"
    assert t.roles[0].company == "Acme" and t.roles[0].start == "2022-01"
    path = docx_builder.build(t, prof, tmp_path / "r.docx")
    text = "\n".join(p.text for p in Document(path).paragraphs)
    assert "Asha Kumar" in text and "Kafka" in text and "Jan 2022" in text


def test_tailor_fallback_without_llm(prof):
    t = asyncio.run(ResumeTailor(FakeLLM([]), prof, TailorCfg()).tailor("Backend Engineer", "Acme", "JD", None))
    assert not t.used_llm and t.roles[0].bullets == prof.experience[0].bullets


def test_email_detection():
    jd = "Questions? privacy@acme.com. To apply, send your CV to careers@acme.co.uk with the role title."
    assert detect_apply_email(jd) == "careers@acme.co.uk"
    assert detect_apply_email("Contact noreply@acme.com") is None
    assert detect_apply_email("Great role, see website.") is None


def test_answerer(prof, answers):
    a = Answerer(prof, answers, None, False, "Backend Engineer", "Acme", "4 years")
    assert a.static("First Name*") == "Asha"
    assert a.static("Last name") == "Kumar"
    assert a.static("Email address") == "asha.jobs@gmail.com"
    assert a.static("LinkedIn Profile") == prof.linkedin
    assert a.static("Will you now or in the future require visa sponsorship?") == "Yes"
    assert a.static("Are you legally authorized to work in the UK?") == "No"
    assert a.static("How many years of experience do you have with Python?") == "4"
    assert asyncio.run(a.answer("Gender", "single choice", ["Male", "Female", "I don't wish to answer"])) == "I don't wish to answer"
    assert asyncio.run(a.answer("Why do you want to join?", "long text", [], required=False)) is None


def test_best_option():
    assert best_option("Yes", ["Select...", "Yes, I will", "No"]) == "Yes, I will"
    assert best_option("No", ["Yes", "No"]) == "No"
    assert best_option("Fluent", ["Basic", "Fluent / Native"]) == "Fluent / Native"


def test_resolver_direct_ats_and_email():
    job = SimpleNamespace(ats_type="lever", ats_token="acme", ats_job_id="0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b",
                          apply_url=None, url="https://jobs.lever.co/acme/x", description="", apply_email=None,
                          final_url=None)
    r = asyncio.run(resolve(job))
    assert r.method == "ats" and r.url.endswith("/apply")
    job2 = SimpleNamespace(ats_type="linkedin", ats_token=None, ats_job_id=None, apply_url=None,
                           url="https://www.linkedin.com/jobs/view/1", description="Please send your resume to jobs@acme.ae",
                           apply_email=None, final_url=None)
    r2 = asyncio.run(resolve(job2))
    assert r2.method == "email" and r2.email == "jobs@acme.ae"
    job2.description = "Great role"
    r3 = asyncio.run(resolve(job2))
    assert r3.method == "manual" and "linkedin" in r3.reason
