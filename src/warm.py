"""Warm companies: ones that already replied positively or invited you to interview.

Their job boards are polled every cycle, their new matching roles go first in the apply queue, and the
3-jobs-per-company limit doesn't apply to them.
"""
from __future__ import annotations

from src import db
from src.filtering.sponsor_registers import normalize_company


def companies() -> set[str]:
    """Normalized names of warm companies."""
    A, C = db.Application, db.OutreachContact
    names = {a.company for a in A.select(A.company).where(A.got_interview == True)}  # noqa: E712
    names |= {c.company for c in C.select(C.company).where(C.status == "replied")}
    replied_apps = [int(s.key.split(":")[1]) for s in db.Setting.select().where(db.Setting.key.startswith("app_replied:"))
                    if s.key.split(":")[1].isdigit()]
    if replied_apps:
        names |= {a.company for a in A.select(A.company).where(A.id.in_(replied_apps))}
    return {normalize_company(n) for n in names if n}


def is_warm(company: str, warm: set[str] | None = None) -> bool:
    return normalize_company(company or "") in (warm if warm is not None else companies())


def boards(warm: set[str]) -> list[db.AtsCompany]:
    """Known job boards of warm companies (matched by board slug)."""
    if not warm:
        return []
    slugs = {"".join(n.split()) for n in warm} | {"-".join(n.split()) for n in warm}
    return list(db.AtsCompany.select().where(db.AtsCompany.token.in_(sorted(slugs)), db.AtsCompany.active == True))  # noqa: E712
