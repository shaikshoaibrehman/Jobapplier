"""Checks that keep LLM output faithful to the master profile."""
from __future__ import annotations

import re

from src.config import Profile
from src.utils import contains_term

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    # "10,000" and "10000" are the same number; decimals like "2.5" are kept as-is.
    return {n.replace(",", "") for n in _NUMBER.findall(text)}
_YEARS_PHRASE = re.compile(r"\b(?:over |nearly |almost |more than )?\d+(?:\.\d+)?\s*\+?\s*(?:years|yrs)\b", re.I)


def years_text(user_years: float, required: int | None, round_up: int) -> tuple[str, dict]:
    whole = int(user_years)
    if required and round_up > 0 and 0 < required - user_years <= round_up:
        return f"{required} years", {"actual": user_years, "stated": f"{required}", "required": required, "rule": "round_up"}
    text = f"{whole}+ years" if whole >= 1 else "under 1 year"
    return text, {"actual": user_years, "stated": text, "required": required, "rule": "as_is"}


def profile_text(prof: Profile) -> str:
    parts = [prof.summary, *prof.skills]
    for role in prof.experience:
        parts += role.bullets
    for proj in prof.projects:
        parts += [proj.description, *proj.tech]
    parts += prof.certifications
    return "\n".join(parts).lower()


def sanitize_skills(proposed: list, prof: Profile, limit: int) -> tuple[list[str], list[str]]:
    corpus = profile_text(prof)
    known = {s.lower(): s for s in prof.skills}
    out, rejected = [], []
    for item in proposed or []:
        skill = str(item).strip()
        if not skill or skill.lower() in {s.lower() for s in out}:
            continue
        if skill.lower() in known:
            out.append(known[skill.lower()])
        elif contains_term(corpus, skill):
            out.append(skill)
        else:
            rejected.append(skill)
    for skill in prof.skills:
        if skill.lower() not in {s.lower() for s in out}:
            out.append(skill)
    return out[:limit], rejected


def sanitize_bullets(proposed: list, original: list[str]) -> tuple[list[str], list[str]]:
    allowed_numbers = _numbers(" ".join(original))
    kept, dropped = [], []
    for item in proposed or []:
        bullet = re.sub(r"^[\s\-*•·]+", "", str(item)).strip()
        if not bullet:
            continue
        if _numbers(bullet) - allowed_numbers:
            dropped.append(bullet)
        else:
            kept.append(bullet)
    if len(kept) < min(2, len(original)):
        return list(original), dropped
    return kept[: max(6, len(original))], dropped


def fix_summary_years(summary: str, text: str) -> str:
    return _YEARS_PHRASE.sub(text, summary, count=1)
