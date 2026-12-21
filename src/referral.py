"""Referral helper: who to ask at the company, and a ready-to-send LinkedIn note. You send it yourself."""
from __future__ import annotations

import re
from urllib.parse import quote_plus

from src.config import Profile

LINKEDIN_NOTE_LIMIT = 300  # LinkedIn connection-request notes are capped at 300 characters


def _role_words(title: str) -> str:
    """'Senior Backend Engineer (Python) - Berlin' -> 'Backend Engineer'."""
    title = re.split(r"\s[-–|@(]\s?|\(", title)[0]
    words = [w for w in title.split() if w.lower() not in {"senior", "sr", "junior", "jr", "lead", "staff", "principal",
                                                            "ii", "iii", "i", "iv"}]
    return " ".join(words[:3]) or "Engineer"


def search_links(company: str, title: str) -> dict[str, str]:
    """LinkedIn people searches: engineers in the same kind of role, and recruiters, at that company."""
    role = _role_words(title)
    base = "https://www.linkedin.com/search/results/people/?keywords="
    return {
        "engineers": base + quote_plus(f'"{company}" {role}'),
        "recruiters": base + quote_plus(f'"{company}" recruiter OR "talent acquisition"'),
    }


def note(prof: Profile, company: str, title: str, years_text: str) -> str:
    """Short, specific, under LinkedIn's 300-character limit."""
    headline = prof.headline.split("|")[0].strip() or "software engineer"
    text = (f"Hi, I'm {prof.first_name}, a {headline} with {years_text} (Python, FastAPI, GenAI). "
            f"I'm applying for the {title} role at {company} and would really value a referral or any advice. "
            f"Happy to share my resume. Thank you!")
    if len(text) > LINKEDIN_NOTE_LIMIT:
        text = (f"Hi, I'm {prof.first_name}, a {headline} ({years_text}). Applying for {title} at {company} - "
                f"would you be open to referring me? Happy to share my resume. Thanks!")
    return text[:LINKEDIN_NOTE_LIMIT]


def message(prof: Profile, company: str, title: str, years_text: str, job_url: str) -> str:
    """Longer version for people you're already connected with (no character limit)."""
    return (f"Hi <name>,\n\nI hope you're well. I'm applying for the {title} role at {company} ({job_url}). "
            f"I'm a {prof.headline.split('|')[0].strip() or 'software engineer'} with {years_text} of experience, "
            f"most recently building Python/FastAPI services and GenAI workflows.\n\n"
            f"Would you be comfortable referring me, or sharing what the team looks for? I can send my resume and a "
            f"short summary to make it easy.\n\nThank you,\n{prof.name}")
