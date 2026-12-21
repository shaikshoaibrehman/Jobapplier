"""Resume quality check on profile.yaml: what recruiters and ATS filters penalise, with concrete fixes.

Rule checks are instant. Optional LLM suggestions rewrite weak bullets but never invent numbers: they leave
[X] placeholders for you to fill with real figures.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.config import Profile
from src.llm.ollama_client import LLMError

_NUMBER = re.compile(r"\d")
_WEAK_START = re.compile(r"^(responsible for|worked on|working on|helped|assisted|involved in|participated in|"
                         r"tasked with|duties included|handled|did|was part of|supported)\b", re.I)
_FIRST_PERSON = re.compile(r"\b(i|me|my)\b", re.I)
_FILLER = re.compile(r"\b(various|several|multiple|etc\.?|and so on|team player|hard[- ]working|go-getter|"
                     r"synergy|results[- ]driven|detail[- ]oriented)\b", re.I)

SUGGEST_SYSTEM = "You improve resume bullet points. You never invent facts or numbers. Return strict JSON only."
SUGGEST_PROMPT = """Rewrite each bullet to be stronger for a recruiter: start with a strong past-tense action verb,
show impact, max 25 words. Do NOT invent numbers or facts: where a metric would help, insert a placeholder like
[X%], [N users], [X ms] for the candidate to fill in with the real value.
Return JSON: {{"bullets": [{{"original": str, "improved": str}}]}}

BULLETS:
{bullets}
"""


@dataclass
class Issue:
    severity: str  # high | medium | low
    where: str
    problem: str
    fix: str


def check(prof: Profile) -> list[Issue]:
    issues: list[Issue] = []
    all_bullets = [(r, b) for r in prof.experience for b in r.bullets]

    if not prof.summary.strip():
        issues.append(Issue("high", "summary", "No summary", "Add 3-4 lines: role, years, core stack, impact."))
    elif len(prof.summary.split()) > 90:
        issues.append(Issue("medium", "summary", f"Summary is {len(prof.summary.split())} words",
                            "Keep it to 50-80 words; recruiters skim the first 2 lines."))
    if prof.summary and not _NUMBER.search(prof.summary.replace("3+", "")):
        issues.append(Issue("low", "summary", "No number in the summary",
                            "Add one concrete result, e.g. scale, % improvement, users served."))

    without_numbers = [(r, b) for r, b in all_bullets if not _NUMBER.search(b)]
    if all_bullets and len(without_numbers) / len(all_bullets) > 0.5:
        issues.append(Issue("high", "experience",
                            f"{len(without_numbers)} of {len(all_bullets)} bullets have no number or metric",
                            "Recruiters look for impact: add real figures (latency, % saved, users, requests/day, "
                            "team size, records processed) to at least half of your bullets."))
    for role, bullet in all_bullets:
        where = f"{role.company}: \"{bullet[:60]}…\""
        if _WEAK_START.match(bullet):
            issues.append(Issue("medium", where, "Starts with a weak phrase",
                                "Start with an action verb: Built, Designed, Reduced, Automated, Led, Improved."))
        if len(bullet.split()) > 35:
            issues.append(Issue("low", where, f"{len(bullet.split())} words long", "Cut to under 25-30 words."))
        if _FIRST_PERSON.search(bullet):
            issues.append(Issue("low", where, "Uses I/me/my", "Resume bullets drop the pronoun."))
        if _FILLER.search(bullet):
            issues.append(Issue("low", where, f"Vague word: '{_FILLER.search(bullet).group(0)}'",
                                "Replace with the specific thing or number."))
    for role in prof.experience:
        if len(role.bullets) > 6:
            issues.append(Issue("medium", role.company, f"{len(role.bullets)} bullets",
                                "Keep the 4-6 strongest per role; older roles need fewer."))
        if len(role.bullets) < 2:
            issues.append(Issue("medium", role.company, "Fewer than 2 bullets", "Add 2-4 achievements."))
    starts = [b.split()[0].lower() for _, b in all_bullets if b.split()]
    repeated = sorted({w for w in starts if starts.count(w) >= 3})
    if repeated:
        issues.append(Issue("low", "experience", f"Same opening verb used 3+ times: {', '.join(repeated)}",
                            "Vary verbs: Built, Designed, Shipped, Automated, Optimised, Integrated, Led."))

    if len(prof.skills) > 30:
        issues.append(Issue("medium", "skills", f"{len(prof.skills)} skills listed",
                            "Keep 15-25 that match your target roles; long lists look padded to recruiters."))
    if not prof.github and not prof.website:
        issues.append(Issue("medium", "links", "No GitHub or portfolio link",
                            "For Python/GenAI roles a GitHub with 2-3 pinned projects helps a lot."))
    if not prof.projects:
        issues.append(Issue("low", "projects", "No projects", "Add 1-2 projects with stack and outcome."))
    if prof.total_experience_years is None:
        issues.append(Issue("low", "total_experience_years", "Not set",
                            f"Set it explicitly (now computed as {prof.years:.1f} -> {prof.whole_years}+ years)."))
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(issues, key=lambda i: order[i.severity])


async def suggest(llm, prof: Profile, limit: int = 5) -> list[tuple[str, str]]:
    """LLM rewrites of the weakest bullets (no number or weak start), with [X] placeholders for real metrics."""
    weak = [b for r in prof.experience for b in r.bullets if not _NUMBER.search(b) or _WEAK_START.match(b)][:limit]
    if not weak or not llm:
        return []
    try:
        data = await llm.json(SUGGEST_SYSTEM, SUGGEST_PROMPT.format(bullets="\n".join(f"- {b}" for b in weak)))
    except LLMError:
        return []
    out = []
    for item in data.get("bullets") or []:
        if isinstance(item, dict) and isinstance(item.get("improved"), str) and isinstance(item.get("original"), str):
            out.append((item["original"], item["improved"]))
    return out


def report(issues: list[Issue], suggestions: list[tuple[str, str]]) -> str:
    icons = {"high": "🔴", "medium": "🟠", "low": "🟡"}
    lines = [f"📝 Resume check: {len(issues)} issue(s)"]
    lines += [f"{icons[i.severity]} {i.where}: {i.problem}\n   → {i.fix}" for i in issues[:25]]
    if suggestions:
        lines.append("\n✍️ Suggested rewrites (replace [X] with your real numbers, then edit profile.yaml):")
        lines += [f"• {orig}\n  ➜ {new}" for orig, new in suggestions]
    if not issues:
        lines.append("Looks good.")
    return "\n".join(lines)
