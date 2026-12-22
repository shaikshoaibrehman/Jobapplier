"""/conversion report and /interview flag."""
from src import conversion, db


def _app(i, source, ats, country, interview=False, remote=False):
    job = db.Job.create(source=source, fingerprint=f"c{i}", url=f"c{i}", title="T", company=f"C{i}",
                        ats_type=ats, country_code=country, remote=remote, status="applied")
    db.Application.create(job=job, method="ats", status="submitted", company=f"C{i}", got_interview=interview)
    return job


def test_report_groups_and_rates(memdb):
    for i in range(10):
        _app(i, "greenhouse", "greenhouse", "DE", interview=i < 3)
    for i in range(10, 20):
        _app(i, "lever", "lever", "AE")
    text = conversion.report(30)
    assert "greenhouse: 10 → 3 (30%)" in text and "lever: 10 → 0 (0%)" in text
    assert "DE: 10 → 3 (30%)" in text and "converts best" in text


def test_empty_and_small_groups(memdb):
    assert "No applications" in conversion.report(30)
    _app(1, "indeed", None, "GB")
    text = conversion.report(30)
    assert "indeed: 1 → 0 (0%)" in text and "Tips appear once" in text


def test_mark_interview(memdb):
    job = _app(1, "personio", "personio", "DE")
    assert conversion.mark_interview(job.id) and db.Application.get().got_interview
    assert not conversion.mark_interview(99999)
