from __future__ import annotations

import asyncio
import json
import logging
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

    async def requirements(self, title: str, company: str, description: str) -> dict:
        return await self.llm.json(prompts.EXTRACT_SYSTEM, prompts.EXTRACT_PROMPT.format(
            title=title, company=company, description=description[:6000]))

    async def tailor(self, title: str, company: str, description: str, required_years: int | None) -> TailoredResume:
        result = self.base(required_years)
        try:
            reqs = await self.requirements(title, company, description)
            experience = "\n".join(
                f"[{i}] {r.title} at {r.company}\n" + "\n".join(f"  - {b}" for b in r.bullets)
                for i, r in enumerate(self.prof.experience)
            )
            projects = "\n".join(f"- {p.name}: {p.description} ({', '.join(p.tech)})" for p in self.prof.projects) or "none"
            data = await self.llm.json(prompts.TAILOR_SYSTEM, prompts.TAILOR_PROMPT.format(
                years_text=result.years_text, max_skills=self.cfg.max_skills, title=title, company=company,
                requirements=json.dumps(reqs)[:3000], skills=", ".join(self.prof.skills), summary=self.prof.summary,
                experience=experience, projects=projects,
            ))
        except LLMError as exc:
            log.warning("Tailoring failed for %s @ %s, using base resume: %s", title, company, exc)
            result.changes.append(f"LLM unavailable, base resume used: {exc}")
            return result

        result.used_llm, result.requirements = True, reqs
        if summary := str(data.get("summary") or "").strip():
            result.summary = guardrails.fix_summary_years(summary, result.years_text)
            result.changes.append("summary rewritten")
        skills, rejected = guardrails.sanitize_skills(data.get("skills"), self.prof, self.cfg.max_skills)
        result.skills = skills
        if rejected:
            result.changes.append(f"rejected invented skills: {', '.join(rejected[:10])}")
        by_index = {int(e.get("index", -1)): e.get("bullets") for e in data.get("experience") or [] if isinstance(e, dict)}
        for i, role in enumerate(result.roles):
            if i in by_index:
                bullets, dropped = guardrails.sanitize_bullets(by_index[i], self.prof.experience[i].bullets)
                role.bullets = bullets
                result.changes.append(f"role {i} bullets rewritten" + (f", {len(dropped)} dropped (new numbers)" if dropped else ""))
        result.keywords_added = [str(k) for k in data.get("keywords_added") or []][:20]
        return result


async def prepare_resume(job: db.Job, tailor: ResumeTailor, generate_pdf: bool) -> db.ResumeVersion:
    tailored = await tailor.tailor(job.title, job.company, job.description, job.required_years)
    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"{job.id}_{safe_filename(job.company, 30)}_{safe_filename(tailor.prof.name, 30)}_Resume"
    docx_path = RESUME_DIR / f"{stem}.docx"
    docx_builder.build(tailored, tailor.prof, docx_path)
    pdf_path = await asyncio.to_thread(docx_builder.to_pdf, docx_path) if generate_pdf else None
    return db.ResumeVersion.create(
        job=job, docx_path=str(docx_path), pdf_path=str(pdf_path) if pdf_path else None,
        keywords_added=json.dumps(tailored.keywords_added), changes=json.dumps(tailored.changes),
        experience_adjustment=json.dumps(tailored.experience_adjustment),
        model=tailor.llm.model if tailored.used_llm else "base",
    )
