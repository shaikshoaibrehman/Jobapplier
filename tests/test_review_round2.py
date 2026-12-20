"""Regression tests for the second code review (visa context, number normalisation, summary years, consent)."""
from src.config import visa_patterns
from src.filtering.visa import VisaDetector
from src.tailoring import guardrails


def d(sponsors=None):
    return VisaDetector(visa_patterns(), lambda c: sponsors or set())


def test_negative_phrases_need_real_context():
    assert d().detect("We welcome US citizens and non-US citizens alike. Visa sponsorship available.", "GB").status == "yes"
    assert d().detect("No relocation needed. Visa sponsorship available.", "DE").status == "yes"
    assert d().detect("Applicants must be a US citizen.", "US").status == "no"
    assert d().detect("We cannot sponsor visas for this role.", "GB").status == "no"


def test_security_clearance_country_specific():
    assert d().detect("Security clearance required. Visa sponsorship provided.", "GB").status == "no"
    assert d().detect("Security clearance required. Visa provided.", "AE").status == "yes"


def test_unknown_country_counts_one_country_specific_hit():
    r = d().detect("Eligible for H-1B, Skilled Worker visa and EU Blue Card.", None)
    assert r.status == "yes" and r.confidence == 0.65


def test_register_sponsor_is_likely_not_yes():
    r = d({"GB"}).detect("Backend engineer", "GB", company="Acme")
    assert r.status == "likely" and r.confidence == 0.6


def test_number_normalisation_and_cap():
    kept, dropped = guardrails.sanitize_bullets(["Built service handling 10000 req/s", "Owned 2 services"],
                                                ["Built service handling 10,000 req/s", "Owned 2 services"])
    assert not dropped and len(kept) == 2
    original = [f"Bullet {i}" for i in range(8)]
    assert len(guardrails.sanitize_bullets(original, original)[0]) == 8


def test_only_first_years_phrase_replaced():
    out = guardrails.fix_summary_years("5 years of backend experience, including 2 years of leadership", "4 years")
    assert out == "4 years of backend experience, including 2 years of leadership"
