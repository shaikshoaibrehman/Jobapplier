"""Which sources / ATS / countries actually lead to interviews (Telegram /conversion).

An application counts as an interview when the company's reply was classified as an interview request
(automatic) or you flagged it with /interview <job id>.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from src import db

MIN_FOR_TIP = 10


def _rate(applied: int, interviews: int) -> str:
    return f"{applied} → {interviews} ({interviews / applied:.0%})" if applied else "0"


def stats(days: int = 30) -> dict[str, dict[str, list[int]]]:
    """{group: {key: [applied, interviews]}} for submitted applications (auto, email) and ones you applied to."""
    A, J = db.Application, db.Job
    since = db.utcnow() - dt.timedelta(days=days)
    rows = (A.select(A, J).join(J)
            .where(A.created_at >= since, (A.status == "submitted") | (J.status == "manual_done")))
    groups: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    seen: set[int] = set()
    for app in rows:
        job = app.job
        if job.id in seen:  # one count per job even with several application rows
            continue
        seen.add(job.id)
        got = A.select().where(A.job == job, A.got_interview == True).exists()  # noqa: E712
        method = job.ats_type if app.method == "ats" and job.ats_type else app.method
        for group, key in (("By source", job.source), ("By method", method),
                           ("By country", job.country_code or "?"), ("Remote", "remote" if job.remote else "on-site")):
            groups[group][key][0] += 1
            groups[group][key][1] += int(got)
    return groups


def report(days: int = 30) -> str:
    groups = stats(days)
    if not groups:
        return f"📊 No applications in the last {days} days yet."
    lines = [f"📊 <b>Conversion (last {days} days)</b>"]
    tips = []
    for group in ("By source", "By method", "By country", "Remote"):
        items = sorted(groups.get(group, {}).items(), key=lambda kv: -kv[1][0])
        if not items:
            continue
        lines.append(f"\n<b>{group}</b>")
        lines += [f"  {key}: {_rate(a, i)}" for key, (a, i) in items[:8]]
        best = [(i / a, key) for key, (a, i) in items if a >= MIN_FOR_TIP]
        if len(best) >= 2:
            (hi, hi_key), (lo, lo_key) = max(best), min(best)
            if hi > lo:
                tips.append(f"{group.lower()}: {hi_key} converts best ({hi:.0%}), {lo_key} least ({lo:.0%})")
    if tips:
        lines.append("\n💡 " + "\n💡 ".join(tips))
    else:
        lines.append(f"\nTips appear once a group has {MIN_FOR_TIP}+ applications.")
    lines.append("Flag interviews you got yourself with /interview &lt;job id&gt;.")
    return "\n".join(lines)


def mark_interview(job_id: int) -> bool:
    app = (db.Application.select().where(db.Application.job == job_id)
           .order_by(db.Application.created_at.desc()).first())
    if not app:
        return False
    app.got_interview = True
    app.save()
    return True
