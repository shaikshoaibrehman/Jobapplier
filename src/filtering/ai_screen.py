"""AI second opinion on jobs that already passed the rule filters: catches what keyword rules miss
(local language required, far too senior, no sponsorship in other words, not really a Python/AI role).

Only jobs that passed the rules are screened (tens per cycle, not thousands). If the AI is unavailable the job
passes on the rules alone, exactly as before.
"""
from __future__ import annotations

import logging
import re

from src.config import Profile
from src.llm.ollama_client import LLMError

log = logging.getLogger(__name__)

SYSTEM = "You screen job postings for a candidate. Be strict and factual. Return strict JSON only."
PROMPT = """Read the job posting and report facts about it.
Return JSON: {{"languages_required": [str], "min_years": int or null, "visa": "yes" | "no" | "unclear",
"role_matches": bool, "blockers": [str], "reason": str}}
- languages_required: human languages the posting says are REQUIRED (not "nice to have"); English counts.
- min_years: minimum years of experience required, null if not stated.
- visa: "no" if it requires existing work authorisation/citizenship/residence or says no sponsorship;
  "yes" if it offers sponsorship or relocation; else "unclear".
- role_matches: true if this is mainly a {target} role the candidate could do with: {skills}.
- blockers: other hard requirements the candidate cannot meet (security clearance, must live in the country now,
  specific degree/licence they lack). Empty list if none.
- reason: one short sentence.

JOB: {title} at {company} ({location})
POSTING:
{description}
"""


def _norm_lang(value: str) -> str:
    return re.sub(r"[^a-z]", "", str(value).lower().split("(")[0])


def decide(data: dict, prof: Profile, round_up: int) -> str | None:
    """Return a rejection reason, or None to keep the job."""
    spoken = {_norm_lang(lang) for lang in prof.languages} | {"english"}
    langs = [lang for lang in data.get("languages_required") or [] if isinstance(lang, str)]
    missing = [lang for lang in langs if _norm_lang(lang) and _norm_lang(lang) not in spoken]
    if missing:
        return f"requires {', '.join(missing)}"
    years = data.get("min_years")
    if isinstance(years, (int, float)) and not isinstance(years, bool) and years > prof.whole_years + round_up + 1:
        return f"requires {int(years)}+ years"
    if data.get("visa") == "no":
        return "no visa sponsorship"
    if data.get("role_matches") is False:
        return "not a matching role"
    blockers = [b for b in data.get("blockers") or [] if isinstance(b, str) and b.strip()]
    if blockers:
        return blockers[0][:80]
    return None


class AIScreener:
    def __init__(self, llm, prof: Profile, targets: list[str], round_up: int, max_per_cycle: int):
        self.llm, self.prof, self.targets = llm, prof, targets
        self.round_up, self.max_per_cycle = round_up, max_per_cycle
        self.used = 0

    def reset(self) -> None:
        self.used = 0

    async def check(self, title: str, company: str, location: str, description: str) -> str | None:
        """Rejection reason, or None (keep). Never raises."""
        if self.used >= self.max_per_cycle or not description:
            return None
        self.used += 1
        from src.tailoring.tailor import compact_text

        try:
            data = await self.llm.json(SYSTEM, PROMPT.format(
                target=", ".join(self.targets[:4]) or "software engineering", skills=", ".join(self.prof.skills[:20]),
                title=title, company=company, location=location, description=compact_text(description)[:3500]))
        except LLMError as exc:
            log.info("AI screening unavailable, keeping job on rules alone: %s", exc)
            return None
        except Exception as exc:  # never let screening break a search cycle
            log.warning("AI screening error, keeping job: %s", exc)
            return None
        reason = decide(data, self.prof, self.round_up)
        if reason:
            log.info("AI screening rejected %s @ %s: %s", title, company, reason)
        return reason
