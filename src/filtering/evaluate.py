from __future__ import annotations

from dataclasses import dataclass

from src.config import AppConfig, Profile
from src.filtering.location import detect_country, is_remote

# Sources whose remote jobs are checked to be open to worldwide / APAC / India candidates.
REMOTE_FRIENDLY = {"himalayas", "weworkremotely", "workingnomads", "hn_hiring"}
from src.filtering.relevance import (fingerprint, is_open_application, must_apply_term, relevance, required_years,
                                     role_key)
from src.filtering.visa import VisaDetector, VisaResult
from src.models import JobListing


@dataclass
class Evaluation:
    listing: JobListing
    fingerprint: str
    role_key: str
    country: str | None
    remote: bool
    visa: VisaResult
    relevance: float
    required_years: int | None
    status: str  # queued | filtered
    reason: str | None


def evaluate(listing: JobListing, cfg: AppConfig, prof: Profile, visa: VisaDetector) -> Evaluation:
    country = listing.country_code or detect_country(listing.location)
    remote = listing.remote or is_remote(listing.location, listing.title)
    text = f"{listing.title}\n{listing.location}\n{listing.description}"
    low = text.lower()
    req = required_years(listing.description)
    targets = (prof.target_titles or []) + cfg.search.keywords
    score = relevance(listing.title, listing.description, targets, prof.skills, prof.years, req,
                      cfg.tailoring.experience_round_up)
    f = cfg.filters
    if is_open_application(listing.title) and listing.ats_type:  # general application on a company board
        score = max(score, f.min_relevance, cfg.apply.min_relevance_to_auto_apply)
    if listing.remote and f.remote_boost:  # no relocation discussion: realistically more interviews
        score = min(1.0, score + f.remote_boost)
    if must_apply_term(listing.title, listing.description, f.must_apply_terms, f.must_apply_requires_tech_title):
        # Must-apply jobs (e.g. Python / AI) pass the match filter and are auto-applied regardless of score.
        score = max(score, f.min_relevance, cfg.apply.min_relevance_to_auto_apply)
    visa_result = visa.detect(text, country, listing.company)

    reason = None
    if country in cfg.search.exclude_countries:
        reason = f"excluded country {country}"
    elif phrase := next((p for p in cfg.search.exclude_phrases if p.lower() in low), None):
        reason = f"excluded phrase '{phrase}'"
    elif remote and not cfg.search.include_remote_worldwide and not country \
            and listing.source not in REMOTE_FRIENDLY:
        reason = "remote (no relocation)"
    elif visa_result.status == "no":
        reason = "no visa sponsorship"
    elif cfg.filters.require_visa and visa_result.confidence < cfg.filters.visa_min_confidence \
            and not (remote and listing.source in REMOTE_FRIENDLY):  # worldwide remote: no visa needed
        reason = f"visa confidence {visa_result.confidence:.2f} below threshold"
    elif score < cfg.filters.min_relevance:
        reason = f"relevance {score:.2f} below threshold"

    return Evaluation(
        listing=listing,
        fingerprint=fingerprint(listing.company, listing.title, country),
        role_key=role_key(listing.company, listing.title),
        country=country,
        remote=remote,
        visa=visa_result,
        relevance=score,
        required_years=req,
        status="filtered" if reason else "queued",
        reason=reason,
    )
