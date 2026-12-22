"""Answer HR/recruiter replies automatically, but only on safe topics.

acknowledgement ("thanks, we'll review"), wants_info (resume, notice period, visa, location, availability,
experience) and rejection get a short reply written only from profile.yaml facts, sent in the same thread.
interview scheduling, salary/offer and anything else are never answered by the agent: they go to Telegram as
"needs you". If the AI is unavailable, the reply is forwarded to Telegram as well.
"""
from __future__ import annotations

import logging
import re

from src.config import Profile
from src.llm.ollama_client import LLMError

log = logging.getLogger(__name__)

SAFE = {"acknowledgement", "wants_info", "rejection"}
CATEGORIES = SAFE | {"interview", "salary_offer", "other"}
MAX_AUTO_REPLIES = 2  # per contact / application thread; after that everything goes to you

SYSTEM = "You handle recruiter emails for a job candidate. Be brief, polite and factual. Return strict JSON only."
PROMPT = """Classify the recruiter's email and, only for safe categories, write the candidate's reply.
Categories:
- acknowledgement: thanks / we received your application / we will review / will get back to you
- wants_info: asks for resume/CV, notice period, visa status, location, availability, years of experience,
  LinkedIn, or similar facts listed below
- rejection: not moving forward / position filled / not a match
- interview: proposes or asks to schedule a call, interview, test or meeting (any time/date/calendar link)
- salary_offer: salary expectations, compensation numbers, offer letter, negotiation
- other: anything else
Return JSON: {{"category": str, "reply": str or null}}
reply: ONLY for acknowledgement, wants_info, rejection; null otherwise. 40-120 words, plain text, no subject,
start with "Dear <their first name or 'Hiring Team'>,", use ONLY the candidate facts below (never invent dates,
numbers, salaries or commitments), do not sign (a signature is added). For wants_info answer exactly what was asked
and say the resume is attached. For rejection: thank them and ask to be considered for future roles.

CANDIDATE FACTS:
{facts}

COMPANY: {company}
RECRUITER EMAIL:
{text}
"""


def facts(prof: Profile) -> str:
    return "\n".join(f"{k}: {v}" for k, v in {
        "Name": prof.name, "Headline": prof.headline.split("|")[0].strip(), "Experience": f"{prof.whole_years}+ years",
        "Location": prof.location, "Notice period": prof.notice_period, "Visa": prof.visa_note,
        "Open to relocation": "yes", "Email": prof.email, "Phone": prof.phone, "LinkedIn": prof.linkedin,
        "Key skills": ", ".join(prof.skills[:10]), "Summary": prof.summary.strip()[:600]}.items() if v)


def signature(prof: Profile) -> str:
    return "\n".join(x for x in ["\nKind regards,", prof.name, prof.phone, prof.email, prof.linkedin] if x)


async def classify_and_reply(llm, prof: Profile, text: str, company: str) -> tuple[str, str | None]:
    """(category, reply body with signature or None). Never raises."""
    if llm is None:
        return "other", None
    try:
        data = await llm.json(SYSTEM, PROMPT.format(facts=facts(prof), company=company, text=text[:2500]))
    except LLMError as exc:
        log.info("Responder AI unavailable: %s", exc)
        return "other", None
    except Exception as exc:
        log.warning("Responder error: %s", exc)
        return "other", None
    category = str(data.get("category") or "other").strip().lower()
    category = category if category in CATEGORIES else "other"
    reply = data.get("reply")
    if category not in SAFE or not isinstance(reply, str) or len(reply.strip()) < 20:
        return category, None
    reply = re.sub(r"\n*(kind regards|best regards|regards|sincerely)[\s\S]*$", "", reply.strip(), flags=re.I)
    return category, f"{reply.strip()}\n{signature(prof)}"


def reply_subject(subject: str) -> str:
    subject = (subject or "").strip()
    return subject if subject.lower().startswith("re:") else f"Re: {subject}" if subject else "Re: your message"


_MEETING = re.compile(
    r"https?://[^\s<>\"')\]]*(?:calendly\.com|cal\.com|outlook\.office\.com/(?:bookwithme|book)|"
    r"outlook\.office365\.com/(?:owa/calendar|book)|calendar\.app\.google|calendar\.google\.com/calendar/appointments|"
    r"zoom\.us/[jw]/|teams\.microsoft\.com/l/meetup-join|meet\.google\.com/|meetings\.hubspot\.com|"
    r"goodtime\.io|greenhouse\.io/[^\s]*schedul|app\.usemotion\.com|savvycal\.com)[^\s<>\"')\]]*", re.I)


def meeting_links(text: str) -> list[str]:
    """Scheduling / video-call links in a recruiter email, in order, without duplicates."""
    return list(dict.fromkeys(m.group(0).rstrip(".,;") for m in _MEETING.finditer(text or "")))[:4]
