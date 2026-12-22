"""Learn what converts: once a week, sources and countries with clearly better interview rates (from /conversion
data, at least MIN_APPS applications each) are boosted: their jobs go earlier in the apply queue and their
countries are searched more often."""
from __future__ import annotations

import datetime as dt
import json
import logging

from src import conversion, db

log = logging.getLogger(__name__)

MIN_APPS = 30


def update(days: int = 60) -> dict[str, list[str]]:
    groups = conversion.stats(days)
    boosted: dict[str, list[str]] = {"sources": [], "countries": []}
    for group, key in (("By source", "sources"), ("By country", "countries")):
        items = [(k, a, i) for k, (a, i) in groups.get(group, {}).items() if a >= MIN_APPS and k != "?"]
        if len(items) < 2:
            continue
        overall = sum(i for _, _, i in items) / max(1, sum(a for _, a, _ in items))
        boosted[key] = [k for k, a, i in items if i / a > overall * 1.25 and i >= 2]
    db.set_setting("learning:boosted", json.dumps(boosted))
    db.set_setting("learning:updated_at", db.utcnow().isoformat())
    if any(boosted.values()):
        log.info("Learning: boosting %s", boosted)
    return boosted


def weekly() -> dict[str, list[str]] | None:
    last = db.get_setting("learning:updated_at")
    if last and db.utcnow() - dt.datetime.fromisoformat(last) < dt.timedelta(days=7):
        return None
    return update()


def boosted() -> dict[str, list[str]]:
    return json.loads(db.get_setting("learning:boosted", "{}") or "{}") or {"sources": [], "countries": []}


def is_boosted(job, b: dict[str, list[str]] | None = None) -> bool:
    b = b if b is not None else boosted()
    return job.source in b.get("sources", []) or (job.country_code or "") in b.get("countries", [])
