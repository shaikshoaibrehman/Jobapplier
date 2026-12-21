import datetime as dt
import os
import time

from src import db, housekeeping
from src.config import HousekeepingCfg


def _resume(tmp_path, job, name, age_days):
    path = tmp_path / f"{name}.docx"
    path.write_text("x")
    rv = db.ResumeVersion.create(job=job, docx_path=str(path))
    db.ResumeVersion.update(created_at=db.utcnow() - dt.timedelta(days=age_days)).where(
        db.ResumeVersion.id == rv.id).execute()
    return path


def test_old_finished_resumes_deleted_pending_kept(memdb, tmp_path, monkeypatch):
    monkeypatch.setattr(housekeeping, "RESUME_DIR", tmp_path)
    monkeypatch.setattr(housekeeping, "SCREENSHOT_DIR", tmp_path / "shots")
    applied = db.Job.create(source="x", fingerprint="a", url="a", title="T", company="A", status="applied")
    pending = db.Job.create(source="x", fingerprint="p", url="p", title="T", company="B", status="manual_pending")
    old_done = _resume(tmp_path, applied, "old_done", 10)
    new_done = _resume(tmp_path, applied, "new_done", 2)
    old_pending = _resume(tmp_path, pending, "old_pending", 10)
    very_old_pending = _resume(tmp_path, pending, "very_old_pending", 40)
    stray = tmp_path / "test_tailored.docx"
    stray.write_text("x")
    os.utime(stray, (time.time() - 9 * 86400,) * 2)
    shots = tmp_path / "shots"
    shots.mkdir()
    shot = shots / "1.png"
    shot.write_text("x")
    os.utime(shot, (time.time() - 20 * 86400,) * 2)

    removed = housekeeping.clean(HousekeepingCfg())
    assert not old_done.exists() and new_done.exists()
    assert old_pending.exists() and not very_old_pending.exists()  # waiting for you: kept 30 days
    assert not stray.exists() and not shot.exists()
    assert removed == {"resumes": 3, "screenshots": 1}
