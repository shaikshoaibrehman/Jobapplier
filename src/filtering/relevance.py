from __future__ import annotations

import hashlib
import re

from src.utils import contains_term

_SENIORITY = {"senior", "sr", "junior", "jr", "lead", "staff", "principal", "mid", "ii", "iii", "iv", "i", "level"}
_SYNONYMS = {"developer": "engineer", "dev": "engineer", "programmer": "engineer", "swe": "engineer",
             "sde": "engineer", "engineering": "engineer", "backend": "back-end", "frontend": "front-end"}
_YEARS = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(?:\d{1,2})?\s*\+?\s*(?:years|yrs|year)", re.I
)


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9+#.-]+", text.lower().replace("back end", "backend").replace("front end", "frontend"))
    return {_SYNONYMS.get(w, w) for w in words if w not in _SENIORITY}


def title_score(title: str, targets: list[str]) -> float:
    job = _tokens(title)
    best = 0.0
    for target in targets:
        wanted = _tokens(target)
        if wanted:
            best = max(best, len(job & wanted) / len(wanted))
    return round(best, 3)


def skill_matches(text: str, skills: list[str]) -> list[str]:
    low = text.lower()
    return [s for s in skills if contains_term(low, s)]


def required_years(text: str) -> int | None:
    low = text.lower()
    found = []
    for m in _YEARS.finditer(low):
        window = low[m.start(): m.end() + 60]
        if "experience" in window or "exp" in low[max(0, m.start() - 40): m.start()]:
            years = int(m.group(1))
            if 0 < years <= 20:
                found.append(years)
    return min(found) if found else None


_TECH_TITLE = re.compile(
    r"engineer|developer|programmer|scientist|analyst|architect|\bsde\b|\bswe\b|devops|\bsre\b|\bqa\b|test|"
    r"automation|data|machine learning|\bml\b|\bai\b|software|back.?end|full.?stack|platform|cloud|technical|"
    r"\bit\b|consultant", re.I)


def term_in(text: str, term: str) -> bool:
    """Acronyms (AI, ML, LLM) match case-sensitively as whole words, so "AI" doesn't match "said" or "Aim"."""
    if term.isupper() and len(term) <= 6:
        return re.search(rf"(?<![A-Za-z]){re.escape(term)}(?![A-Za-z])", text) is not None
    return contains_term(text.lower(), term)


def must_apply_term(title: str, description: str, terms: list[str], require_tech_title: bool) -> str | None:
    """A must-apply term in the title always counts; in the description only for technical job titles
    (every job at an AI company mentions "AI", including Sales and HR)."""
    for term in terms:
        if term_in(title, term):
            return term
    if require_tech_title and not _TECH_TITLE.search(title):
        return None
    return next((term for term in terms if term_in(description, term)), None)


def relevance(title: str, description: str, targets: list[str], skills: list[str],
              user_years: float, req_years: int | None, round_up: int) -> float:
    t = title_score(title, targets)
    s = min(1.0, len(skill_matches(f"{title}\n{description}", skills)) / 8)
    score = 0.55 * t + 0.45 * s
    if req_years and req_years - user_years > round_up + 1:
        score *= 0.7
    return round(score, 3)


def role_key(company: str, title: str) -> str:
    """Same company + same title = same role, whatever site or city it was posted on."""
    from src.filtering.sponsor_registers import normalize_company

    norm_title = " ".join(re.sub(r"[^a-z0-9]+", " ", re.sub(r"\(.*?\)", " ", (title or "").lower())).split())
    return hashlib.sha1(f"{normalize_company(company or '')}|{norm_title}".encode()).hexdigest()


def fingerprint(company: str, title: str, country: str | None) -> str:
    from src.filtering.sponsor_registers import normalize_company

    norm_title = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return hashlib.sha1(f"{normalize_company(company or '')}|{norm_title}|{country or ''}".encode()).hexdigest()


OPEN_APPLICATION = re.compile(r"open application|general application|unsolicited application|speculative application|"
                              r"talent pool|talent community|future opportunit|don.t see (a|the) (role|job)|"
                              r"initiativbewerbung|open sollicitatie", re.I)


def is_open_application(title: str) -> bool:
    """'Open application' / 'Talent pool' postings: a company's way to receive CVs without a specific opening."""
    return bool(OPEN_APPLICATION.search(title or ""))
