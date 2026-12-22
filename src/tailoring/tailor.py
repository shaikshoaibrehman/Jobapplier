from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

from src import db
from src.config import RESUME_DIR, Profile, Role, TailorCfg
from src.llm import prompts
from src.llm.ollama_client import LLMError, OllamaClient
from src.tailoring import docx_builder, guardrails
from src.utils import safe_filename

log = logging.getLogger(__name__)


@dataclass
class TailoredResume:
    summary: str
    skills: list[str]
    roles: list[Role]
    keywords_added: list[str] = field(default_factory=list)
    requirements: dict = field(default_factory=dict)
    changes: list[str] = field(default_factory=list)
    experience_adjustment: dict = field(default_factory=dict)
    years_text: str = ""
    used_llm: bool = False


class ResumeTailor:
    def __init__(self, llm: OllamaClient, prof: Profile, cfg: TailorCfg):
        self.llm, self.prof, self.cfg = llm, prof, cfg

    def base(self, required_years: int | None) -> TailoredResume:
        text, adj = guardrails.years_text(self.prof.years, required_years, self.cfg.experience_round_up)
        return TailoredResume(
            summary=guardrails.fix_summary_years(self.prof.summary, text), skills=self.prof.skills[: self.cfg.max_skills],
            roles=[r.model_copy() for r in self.prof.experience], experience_adjustment=adj, years_text=text,
        )

    async def cover_letter(self, title: str, company: str, description: str, years_text: str) -> str | None:
        """Short 3-paragraph cover letter from profile facts only; None when the AI is unavailable."""
        facts = {
            "name": self.prof.name, "headline": self.prof.headline, "years": years_text, "summary": self.prof.summary,
            "skills": self.prof.skills[:20], "location": self.prof.location, "notice_period": self.prof.notice_period,
            "visa_note": self.prof.visa_note,
            "experience": [{"title": r.title, "company": r.company, "bullets": r.bullets[:4]}
                           for r in self.prof.experience[:3]],
        }
        try:
            data = await self.llm.json(prompts.COVER_SYSTEM, prompts.COVER_PROMPT.format(
                title=title, company=company, description=compact_text(description or "")[:2500],
                facts=json.dumps(facts)[:3500]))
        except LLMError as exc:
            log.info("Cover letter skipped: %s", exc)
            return None
        text = str(data.get("cover_letter") or "").strip()
        return text if 300 <= len(text) <= 2000 else None

    async def tailor(self, title: str, company: str, description: str, required_years: int | None) -> TailoredResume:
        result = self.base(required_years)
        try:
            experience = "\n".join(
                f"[{i}] {r.title} at {r.company}\n" + "\n".join(f"  - {b}" for b in r.bullets)
                for i, r in enumerate(self.prof.experience)
            )
            projects = "\n".join(f"- {p.name}: {p.description} ({', '.join(p.tech)})" for p in self.prof.projects) or "none"
            # One LLM call per job (reading the JD and rewriting in the same pass) halves tailoring time on CPU.
            data = await self.llm.json(prompts.TAILOR_SYSTEM, prompts.TAILOR_PROMPT.format(
                years_text=result.years_text, max_skills=self.cfg.max_skills, title=title, company=company,
                description=compact_text(description)[:MAX_JD_CHARS], skills=", ".join(self.prof.skills),
                summary=self.prof.summary, experience=experience, projects=projects,
            ))
        except LLMError as exc:
            log.warning("Tailoring failed for %s @ %s, using base resume: %s", title, company, exc)
            result.changes.append(f"LLM unavailable, base resume used: {exc}")
            return result

        try:
            return self._merge(result, data, {})
        except Exception as exc:  # malformed LLM output must never cost the user a resume
            log.warning("Unusable LLM output for %s @ %s, using base resume: %r", title, company, exc)
            fallback = self.base(required_years)
            fallback.changes.append(f"LLM output unusable, base resume used: {type(exc).__name__}")
            return fallback

    def _merge(self, result: TailoredResume, data: dict, reqs: dict) -> TailoredResume:
        result.used_llm, result.requirements = True, reqs
        raw_summary = data.get("summary")
        if isinstance(raw_summary, list):  # some models return the summary as a list of sentences
            raw_summary = " ".join(s for s in raw_summary if isinstance(s, str))
        if summary := (raw_summary.strip() if isinstance(raw_summary, str) else ""):
            result.summary = guardrails.fix_summary_years(summary, result.years_text)
            result.changes.append("summary rewritten")
        skills, rejected = guardrails.sanitize_skills(_as_list(data.get("skills")), self.prof, self.cfg.max_skills)
        result.skills = skills
        if rejected:
            result.changes.append(f"rejected invented skills: {', '.join(rejected[:10])}")
        by_index: dict[int, list] = {}
        for entry in _as_list(data.get("experience")):
            if not isinstance(entry, dict):
                continue
            try:
                by_index[int(entry["index"])] = _as_list(entry.get("bullets"))
            except (KeyError, TypeError, ValueError):
                continue  # one malformed role entry; the others still apply
        for i, role in enumerate(result.roles):
            if by_index.get(i):
                bullets, dropped = guardrails.sanitize_bullets(by_index[i], self.prof.experience[i].bullets)
                role.bullets = bullets
                result.changes.append(f"role {i} bullets rewritten" + (f", {len(dropped)} dropped (new numbers)" if dropped else ""))
        result.keywords_added = [str(k) for k in _as_list(data.get("keywords_added"))][:20]
        return result


MAX_JD_CHARS = 5000


def compact_text(text: str) -> str:
    """Fewer tokens = faster local LLM: drop markdown symbols, links and repeated whitespace."""
    text = re.sub(r"\(https?://[^)]*\)|https?://\S+", "", text or "")
    text = re.sub(r"[*#_`>|]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", re.sub(r"[ \t]+", " ", text)).strip()


def _as_list(value) -> list:
    """LLMs sometimes return a string where a list was asked for; iterating it would yield characters."""
    return value if isinstance(value, list) else []


async def prepare_resume(job: db.Job, tailor: ResumeTailor, generate_pdf: bool) -> db.ResumeVersion:
    tailored = await tailor.tailor(job.title, job.company, job.description, job.required_years)
    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"{job.id}_{safe_filename(job.company, 30)}_{safe_filename(tailor.prof.name, 30)}_Resume"
    docx_path = RESUME_DIR / f"{stem}.docx"
    docx_builder.build(tailored, tailor.prof, docx_path)
    pdf_path = await asyncio.to_thread(docx_builder.to_pdf, docx_path) if generate_pdf else None
    cover = await tailor.cover_letter(job.title, job.company, job.description or "", tailored.years_text) \
        if tailor.cfg.cover_letter and tailored.used_llm else None
    return db.ResumeVersion.create(
        job=job, docx_path=str(docx_path), pdf_path=str(pdf_path) if pdf_path else None,
        keywords_added=json.dumps(tailored.keywords_added), changes=json.dumps(tailored.changes),
        experience_adjustment=json.dumps(tailored.experience_adjustment),
        model=tailor.llm.model if tailored.used_llm else "base", cover_letter=cover,
    )
