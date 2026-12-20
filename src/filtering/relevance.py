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
