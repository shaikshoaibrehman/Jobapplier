"""Cold-email text: LLM-written per company, with a fixed template as fallback."""
from __future__ import annotations

import logging
import re

from src.config import Profile
from src.llm import prompts
from src.llm.ollama_client import LLMError, OllamaClient

log = logging.getLogger(__name__)

OPT_OUT = "If this isn't relevant, just reply \"no\" and I won't contact you again."


def signature(prof: Profile) -> str:
    return "\n".join(filter(None, [prof.name, prof.headline, prof.phone, prof.email, prof.linkedin]))


def _finish(body: str, prof: Profile) -> str:
    body = re.split(r"\n\s*(best regards|kind regards|regards|sincerely|thanks|thank you)[,!\s]*\n", body,
                    flags=re.I)[0].rstrip()
    return f"{body}\n\nKind regards,\n{signature(prof)}\n\n{OPT_OUT}"


def template(prof: Profile, company: str, roles: list[str], years_text: str) -> tuple[str, str]:
    role = roles[0] if roles else (prof.target_titles[0] if prof.target_titles else prof.headline or "Software Engineer")
    visa = prof.visa_note or "I am based in India and would need visa sponsorship to relocate."
    body = (
        f"Dear {company} Recruiting Team,\n\n"
        f"I'm a {prof.headline or 'software engineer'} with {years_text} of experience, and I'd like to be considered "
        f"for {role} or similar roles at {company}. {prof.summary.strip()}\n\n"
        f"{visa} My resume is attached; I'd be glad to share more or have a short call."
    )
    return f"{role} – {prof.name} – open to relocation"[:90], _finish(body, prof)


AGENCY_REGION = {"AE": "the Gulf", "SA": "the Gulf", "QA": "the Gulf", "KW": "the Gulf", "OM": "the Gulf",
                 "BH": "the Gulf", "GB": "the UK", "DE": "Germany", "NL": "the Netherlands", "IE": "Ireland",
                 "SG": "Singapore"}


def agency_template(prof: Profile, agency: str, years_text: str, country: str | None = None) -> tuple[str, str]:
    region = AGENCY_REGION.get((country or "").upper(), "the Gulf" if not country else "your market")
    roles = ", ".join(prof.target_titles[:3]) or prof.headline or "Python Backend Engineer"
    visa = prof.visa_note or "I am based in India and would need visa sponsorship to relocate."
    skills = ", ".join(prof.skills[:8])
    body = (
        f"Dear {agency} Team,\n\n"
        f"I'm a {prof.headline.split('|')[0].strip() or 'software engineer'} with {years_text} of experience "
        f"({skills}), looking for {roles} roles with your clients in {region}. {prof.summary.strip()}\n\n"
        f"{visa} I'm available on {prof.notice_period} notice and open to relocating. My resume is attached; "
        f"I'd be glad to be considered for any suitable openings."
    )
    first_role = prof.target_titles[0] if prof.target_titles else "Python Backend Engineer"
    return f"CV: {first_role} – {years_text} – open to relocate to {region}"[:110], _finish(body, prof)


async def compose(llm: OllamaClient | None, prof: Profile, company: str, about: str, roles: list[str],
                  years_text: str, use_llm: bool, agency: bool = False,
                  country: str | None = None) -> tuple[str, str]:
    if agency:  # agencies want a clear, standard CV submission, not a company-specific pitch
        return agency_template(prof, company, years_text, country)
    if use_llm and llm:
        try:
            data = await llm.json(prompts.OUTREACH_SYSTEM, prompts.OUTREACH_PROMPT.format(
                company=company, about=about or "(no description available)",
                roles_line=f" such as {', '.join(roles[:3])}" if roles else "",
                visa_note=prof.visa_note or "the candidate is based in India and needs visa sponsorship",
                name=prof.name, headline=prof.headline, years_text=years_text, summary=prof.summary,
                skills=", ".join(prof.skills[:12]),
            ))
            subject, body = data.get("subject"), data.get("body")
            if isinstance(subject, str) and isinstance(body, str) and subject.strip() and len(body.strip()) > 80:
                return subject.strip()[:120], _finish(body.strip(), prof)
        except LLMError as exc:
            log.info("Outreach email for %s fell back to template: %s", company, exc)
    return template(prof, company, roles, years_text)


def followup(prof: Profile, company: str, original_subject: str) -> tuple[str, str]:
    subject = original_subject if original_subject.lower().startswith("re:") else f"Re: {original_subject}"
    body = (f"Dear {company} Recruiting Team,\n\nI wanted to briefly follow up on my note from last week in case it "
            f"got buried. I'm still very interested in opportunities at {company} and happy to share anything else "
            f"that would help.")
    return subject, _finish(body, prof)
