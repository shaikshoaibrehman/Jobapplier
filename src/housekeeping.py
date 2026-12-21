"""Delete tailored resumes and screenshots that are no longer needed, so the folders don't keep growing."""
from __future__ import annotations

import datetime as dt
import logging
import time
from pathlib import Path

from src import db
from src.config import RESUME_DIR, SCREENSHOT_DIR, HousekeepingCfg

log = logging.getLogger(__name__)

PENDING = ("queued", "applying", "deferred", "manual_pending")  # you may still need these resumes


def _delete(path: str | Path | None) -> bool:
    if not path:
        return False
    p = Path(path)
    try:
        if p.exists():
            p.unlink()
            return True
    except OSError as exc:  # e.g. file open in Word
        log.info("Could not delete %s: %s", p, exc)
    return False


def clean(cfg: HousekeepingCfg) -> dict[str, int]:
    now = db.utcnow()
    done_cutoff = now - dt.timedelta(days=cfg.keep_resumes_days)
    pending_cutoff = now - dt.timedelta(days=cfg.keep_pending_resumes_days)
    removed = {"resumes": 0, "screenshots": 0}
    referenced: set[str] = set()

    R = db.ResumeVersion
    for rv in R.select(R, db.Job).join(db.Job):
        cutoff = pending_cutoff if rv.job.status in PENDING else done_cutoff
        paths = [rv.docx_path, rv.pdf_path]
        if rv.created_at < cutoff:
            removed["resumes"] += sum(_delete(p) for p in paths)
        else:
            referenced |= {str(Path(p).resolve()) for p in paths if p}

    # Files with no database record (test runs, old versions) follow the "done" rule by file age.
    if RESUME_DIR.exists():
        limit = time.time() - cfg.keep_resumes_days * 86400
        for f in RESUME_DIR.glob("*.*"):
            if str(f.resolve()) not in referenced and f.stat().st_mtime < limit:
                removed["resumes"] += _delete(f)
    if SCREENSHOT_DIR.exists():
        limit = time.time() - cfg.keep_screenshots_days * 86400
        for f in SCREENSHOT_DIR.glob("*.png"):
            if f.stat().st_mtime < limit:
                removed["screenshots"] += _delete(f)
    if any(removed.values()):
        log.info("Housekeeping: deleted %d resume file(s), %d screenshot(s)", removed["resumes"], removed["screenshots"])
    return removed
