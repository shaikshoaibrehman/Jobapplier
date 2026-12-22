"""Extra job titles you qualify for (Telegram /titles): suggested by the AI from your profile, added only when you
approve them, then searched and matched like the keywords in config.yaml."""
from __future__ import annotations

import json
import logging

from src import db
from src.llm.ollama_client import LLMError

log = logging.getLogger(__name__)

FALLBACK = ["Platform Engineer", "Integration Engineer", "ML Engineer Python", "Solutions Engineer", "API Engineer",
            "Automation Engineer", "Software Engineer AI", "LLM Engineer", "Data Engineer Python", "Cloud Engineer Python"]
SYSTEM = "You are a tech recruiter. Return strict JSON only."
PROMPT = """Suggest 10 job titles (as used in job postings abroad) this candidate is qualified for, that are NOT
already in their list. Similar seniority (around {years} years), based on their skills. Short titles only.
Return JSON: {{"titles": [str]}}
CURRENT TITLES: {current}
SKILLS: {skills}
HEADLINE: {headline}
"""


def approved() -> list[str]:
    return json.loads(db.get_setting("titles:approved", "[]") or "[]")


def pending() -> list[str]:
    return json.loads(db.get_setting("titles:pending", "[]") or "[]")


async def suggest(llm, prof, current: list[str]) -> list[str]:
    have = {t.lower() for t in current + approved()}
    titles: list[str] = []
    if llm is not None:
        try:
            data = await llm.json(SYSTEM, PROMPT.format(years=prof.whole_years, current=", ".join(current),
                                                        skills=", ".join(prof.skills[:25]), headline=prof.headline))
            titles = [str(t).strip() for t in data.get("titles") or [] if isinstance(t, str)]
        except LLMError as exc:
            log.info("Title suggestions from AI unavailable: %s", exc)
    titles = titles or FALLBACK
    out = list(dict.fromkeys(t[:60] for t in titles if t and t.lower() not in have))[:12]
    db.set_setting("titles:pending", json.dumps(out))
    return out


def approve(titles: list[str]) -> list[str]:
    merged = list(dict.fromkeys(approved() + [t for t in titles if t]))
    db.set_setting("titles:approved", json.dumps(merged))
    return merged


def apply_to(cfg, prof=None, searcher=None) -> None:
    """Merge approved titles into search keywords (and the search's match targets)."""
    extra = approved()
    if not extra:
        return
    cfg.search.keywords = list(dict.fromkeys(cfg.search.keywords + extra))
    if searcher is not None and prof is not None:
        searcher.targets = (prof.target_titles or []) + cfg.search.keywords
