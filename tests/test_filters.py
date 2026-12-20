from src.ats import detect_ats
from src.config import visa_patterns
from src.filtering.evaluate import evaluate
from src.filtering.location import detect_country
from src.filtering.relevance import fingerprint, relevance, required_years, title_score
from src.filtering.sponsor_registers import normalize_company
from src.filtering.visa import VisaDetector
from src.models import JobListing


def detector(sponsors=None):
    return VisaDetector(visa_patterns(), lambda c: sponsors or set())


def test_location():
    assert detect_country("London, England, United Kingdom") == "GB"
    assert detect_country("San Francisco, CA") == "US"
    assert detect_country("Toronto, ON") == "CA"
    assert detect_country("Dubai, United Arab Emirates") == "AE"
    assert detect_country("Bengaluru, Karnataka, India") == "IN"
    assert detect_country("Riyadh") == "SA"
    assert detect_country("Somewhere") is None


def test_visa_positive_negative():
    d = detector()
    assert d.detect("We offer visa sponsorship and relocation support.", "DE").status == "yes"
    r = d.detect("Skilled Worker visa sponsorship available", "GB")
    assert r.status == "yes" and r.visa_type
    assert d.detect("Unfortunately we cannot sponsor visas. Visa sponsorship not available.", "GB").status == "no"
    assert d.detect("Python engineer role", "GB").status == "unknown"


def test_visa_gulf_default_and_register():
    assert detector().detect("Python engineer", "AE").status == "likely"
    r = detector({"GB"}).detect("Python engineer", "GB", company="Monzo Bank Ltd")
    assert r.status == "likely" and r.known_sponsor and r.confidence >= 0.55


def test_normalize_company():
    assert normalize_company("Monzo Bank Limited") == normalize_company("monzo bank ltd") == "monzo bank"
    assert normalize_company("Adyen N.V.") == "adyen"


def test_relevance_and_years():
    assert title_score("Senior Backend Developer", ["Backend Engineer"]) == 1.0
    assert title_score("Marketing Manager", ["Backend Engineer"]) == 0.0
    assert required_years("You have 4+ years of experience with Python") == 4
    assert required_years("3-5 years experience in backend") == 3
    assert required_years("Founded 10 years ago") is None
    score = relevance("Backend Engineer", "Python Django AWS Docker Kafka", ["Backend Engineer"],
                      ["Python", "Django", "AWS", "Docker", "Kafka"], 3, 4, 1)
    assert score > 0.7


def test_fingerprint_stable():
    assert fingerprint("Acme Ltd", "Backend Engineer!", "GB") == fingerprint("acme ltd", "backend engineer", "GB")


def test_ats_detection():
    assert detect_ats("https://boards.greenhouse.io/monzo/jobs/12345") == ("greenhouse", "monzo", "12345")
    assert detect_ats("https://jobs.lever.co/palantir/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b").ats == "lever"
    assert detect_ats("https://jobs.ashbyhq.com/openai/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b").token == "openai"
    assert detect_ats("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x").ats == "workday"
    assert detect_ats("https://www.linkedin.com/jobs/view/123").ats == "linkedin"
    assert detect_ats("https://acme.com/careers?gh_jid=987").job_id == "987"


def test_evaluate(cfg, prof):
    good = JobListing(source="x", url="u1", title="Backend Engineer", company="Acme", location="Berlin, Germany",
                      description="Python, Django, AWS, Docker. We offer visa sponsorship and relocation package.")
    ev = evaluate(good, cfg, prof, detector())
    assert ev.status == "queued" and ev.country == "DE"
    india = good.model_copy(update={"location": "Pune, India"})
    assert evaluate(india, cfg, prof, detector()).reason.startswith("excluded country")
    nosponsor = good.model_copy(update={"description": "Python. Must have the right to work in Germany."})
    assert evaluate(nosponsor, cfg, prof, detector()).reason == "no visa sponsorship"
