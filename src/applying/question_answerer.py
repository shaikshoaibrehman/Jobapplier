from __future__ import annotations

import json
import logging
import re

from src.config import Answers, Profile
from src.llm import prompts
from src.llm.ollama_client import LLMError, OllamaClient

log = logging.getLogger(__name__)


_WORK_AUTH = re.compile(r"sponsor|visa|work (authori[sz]ation|permit)|right to work|authori[sz]ed to work|"
                        r"eligib\w* to work|immigration", re.I)


_LANGUAGES = ("english", "spanish", "french", "german", "japanese", "mandarin", "chinese", "cantonese", "arabic",
              "hindi", "portuguese", "italian", "dutch", "korean", "russian", "polish", "swedish", "danish",
              "norwegian", "finnish", "turkish", "tamil", "telugu", "kannada", "malayalam", "marathi", "bengali",
              "urdu", "gujarati", "punjabi", "malay", "indonesian", "thai", "vietnamese", "hebrew", "greek")
_LEVEL_FLUENT = ("full professional", "fluent", "professional working", "professional", "advanced", "proficient",
                 "c2", "c1", "native", "bilingual", "yes")
_LEVEL_NONE = ("none", "no proficiency", "not applicable", "n/a", "elementary", "beginner", "basic", "a1", "no")


def _language_question(label: str) -> str | None:
    text = _clean_label(label).lower()
    for language in _LANGUAGES:
        if text.startswith(language) and len(text) <= 40:
            return language  # e.g. "English (ENG)" in a language grid
        if language in text and re.search(r"proficien|fluen|level|speak|written|spoken", text):
            return language
    return None


def _year(value: str) -> str:
    """'2019-06', 'June 2019', '2019' -> '2019' (year fields and dropdowns expect just the year)."""
    m = re.search(r"\b(19|20)\d{2}\b", value or "")
    return m.group(0) if m else ""


def _clean_label(label: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*✱]", "", label)).strip()


def norm_question(label: str) -> str:
    """Key for remembered answers. 80 chars matches how unanswered questions are reported."""
    return _clean_label(label).lower().rstrip("?:. ")[:80]


def remember_answer(label: str, answer: str) -> None:
    from src import db

    db.LearnedAnswer.insert(question=norm_question(label), label=_clean_label(label), answer=answer.strip()) \
        .on_conflict(conflict_target=[db.LearnedAnswer.question],
                     update={db.LearnedAnswer.answer: answer.strip()}).execute()


def _load_learned() -> dict[str, str]:
    try:
        from src import db

        return {r.question: r.answer for r in db.LearnedAnswer.select()}
    except Exception:  # database not initialised (unit tests) -> nothing learned yet
        return {}


def best_option(answer: str, options: list[str]) -> str | None:
    if not options:
        return answer
    a = answer.strip().lower()
    opts = [(o, o.strip().lower()) for o in options if o.strip() and not o.lower().startswith(("select", "choose", "--"))]
    for o, low in opts:
        if low == a:
            return o
    if a in ("yes", "no"):
        return next((o for o, low in opts if re.match(rf"{a}\b", low)), None)
    if "decline" in a or "prefer not" in a:
        return next((o for o, low in opts if re.search(r"decline|prefer not|don.?t wish|not to (say|answer|disclose)|rather not", low)), None)
    for o, low in opts:
        if low.startswith(a) or a in low:
            return o
    for o, low in opts:
        if low in a and len(low) > 2:
            return o
    # "Bachelor of Technology, Computer Science" -> "Bachelor's Degree"; "Bangalore, India" -> "India"
    words = [w for w in re.findall(r"[a-z]{4,}", a) if w not in {"with", "from", "and", "the"}]
    for word in words:
        hits = [o for o, low in opts if re.search(rf"\b{word}", low)]
        if len(hits) == 1:
            return hits[0]
    return None


class Answerer:
    def __init__(self, prof: Profile, answers: Answers, llm: OllamaClient | None, use_llm: bool,
                 job_title: str = "", company: str = "", years_text: str = ""):
        self.prof, self.answers, self.llm, self.use_llm = prof, answers, llm, use_llm
        self.job_title, self.company = job_title, company
        self.learned = _load_learned()
        role = prof.current_role
        edu = prof.education[0] if prof.education else None
        country = prof.location.split(",")[-1].strip() if prof.location else ""
        stated = re.sub(r"\D.*", "", years_text) if years_text else ""
        self.years = str(max(int(stated or 0), prof.whole_years))
        website = prof.website or prof.github or prof.linkedin
        self.profile_map: list[tuple[re.Pattern, str]] = [
            (re.compile(p, re.I), v) for p, v in [
                (r"\b(first|given|fore) ?name\b|^first$", prof.first_name),
                (r"\b(last|family|sur) ?name\b|^surname$|^last$", prof.last_name),
                (r"preferred (first )?name", prof.first_name),
                (r"^(full )?name$|^your (full )?name$|^legal name$|^candidate name$", prof.name),
                (r"e-?mail", prof.email),
                (r"phone|mobile|telephone|contact number", prof.phone),
                (r"linkedin", prof.linkedin),
                (r"github", prof.github),
                (r"website|portfolio|personal (site|url)|^url$|other (link|url)", website),
                (r"current (company|employer)|(most )?recent (employer|company)|^company( name)?$|^employer$|"
                 r"^organi[sz]ation$|^org$", role.company if role else ""),
                (r"^(school|university|college|institution)\b|school name|name of (school|university|college)",
                 edu.institution if edu else ""),
                (r"^degree\b|degree (type|level|obtained)|highest (level of )?(education|qualification)",
                 edu.degree if edu else ""),
                (r"discipline|field of study|major\b|area of study|speciali[sz]ation", edu.field if edu else ""),
                (r"(end|graduation|completion) (date )?year|year of graduation", _year(edu.year) if edu else ""),
                (r"(end|graduation|completion) (date )?month|month of graduation", edu.end_month if edu else ""),
                (r"start (date )?year", _year(edu.start_year) if edu else ""),
                (r"current (job )?title|^title$|current (role|position)", role.title if role else ""),
                (r"^country$|country of residence", country),
                (r"^(current )?(city|location)\b|^address$|where are you (currently )?(based|located)", prof.location),
            ]
        ]

    def _fill(self, template: str) -> str:
        return template.format(notice_period=self.prof.notice_period, expected_salary=self.prof.expected_salary,
                               years=self.years, location=self.prof.location)

    def static(self, label: str) -> str | None:
        text = _clean_label(label)
        if not text:
            return None
        for pattern, value in self.profile_map:
            if pattern.search(text):
                return value or None
        for rule in self.answers.rules:
            if any(re.search(p, text, re.I) for p in rule.patterns):
                return self._fill(rule.answer)
        return None

    async def answer(self, label: str, kind: str, options: list[str] | None = None, required: bool = False) -> str | None:
        options = options or []
        if (mine := self.learned_answer(label)) is not None:  # your own answer from Telegram wins
            chosen = best_option(mine, options) if options else mine
            if chosen:
                return chosen
        if not options and kind in ("text", "long text") and self.prof.visa_note and _WORK_AUTH.search(label):
            return self.prof.visa_note
        if language := _language_question(label):
            return self.language_answer(language, options)
        static = self.static(label)
        if static:
            chosen = best_option(static, options)
            if chosen:
                return chosen
        if not required or not self.use_llm or not self.llm:
            return None
        return await self._llm_answer(label, kind, options)

    def learned_answer(self, label: str) -> str | None:
        key = norm_question(label)
        if not key:
            return None
        if key in self.learned:
            return self.learned[key]
        for question, answer in self.learned.items():  # labels reported truncated / slightly longer
            if len(question) >= 15 and (key.startswith(question) or question.startswith(key)):
                return answer
        return None

    def language_answer(self, language: str, options: list[str]) -> str | None:
        """Proficiency questions ("English (ENG)", "Spanish proficiency"): use profile.languages, e.g.
        ["English (Fluent)", "Hindi (Native)"]; languages not listed are answered with the lowest level."""
        entry = next((e for e in self.prof.languages if language in e.lower()), None)
        if entry is None:
            prefs = _LEVEL_NONE
        elif "native" in entry.lower() or "bilingual" in entry.lower():
            prefs = ("native", "bilingual", *_LEVEL_FLUENT)
        else:
            prefs = _LEVEL_FLUENT
        if not options:
            return "None" if entry is None else ("Native" if prefs[0] == "native" else "Fluent")
        for pref in prefs:
            for option in options:
                if re.search(rf"\b{re.escape(pref)}\b", option.lower()):
                    return option
        return None

    async def _llm_answer(self, label: str, kind: str, options: list[str]) -> str | None:
        options_block = f"OPTIONS: {json.dumps(options)}" if options else ""
        profile = {
            "name": self.prof.name, "location": self.prof.location, "years_experience": self.years,
            "headline": self.prof.headline, "summary": self.prof.summary, "skills": self.prof.skills,
            "current_role": self.prof.current_role.model_dump() if self.prof.current_role else None,
            "education": [e.model_dump() for e in self.prof.education], "needs_visa_sponsorship": True,
            "notice_period": self.prof.notice_period, "expected_salary": self.prof.expected_salary,
        }
        try:
            data = await self.llm.json(prompts.ANSWER_SYSTEM, prompts.ANSWER_PROMPT.format(
                question=_clean_label(label), kind=kind, options_block=options_block, title=self.job_title,
                company=self.company, profile=json.dumps(profile)[:4000]))
        except LLMError as exc:
            log.info("LLM answer failed for '%s': %s", label, exc)
            return None
        answer = str(data.get("answer") or "").strip()
        if not answer:
            return None
        return best_option(answer, options) if options else answer
