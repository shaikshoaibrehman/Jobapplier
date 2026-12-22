"""Weekly learning: sources/countries with better interview rates are boosted."""
from src import db, learning


def _apps(source, country, n, interviews):
    for i in range(n):
        job = db.Job.create(source=source, fingerprint=f"{source}{country}{i}", url=f"{source}{country}{i}",
                            title="T", company=f"{source}{country}{i}", country_code=country, status="applied")
        db.Application.create(job=job, method="ats", status="submitted", company=job.company,
                              got_interview=i < interviews)


def test_boosts_clear_winners_only(memdb):
    _apps("greenhouse", "DE", 30, 6)
    _apps("indeed", "AE", 30, 0)
    b = learning.update()
    assert b == {"sources": ["greenhouse"], "countries": ["DE"]}
    job = db.Job.get(db.Job.source == "greenhouse")
    assert learning.is_boosted(job) and learning.weekly() is None  # not again within a week


def test_no_boost_with_little_data(memdb):
    _apps("greenhouse", "DE", 5, 3)
    assert learning.update() == {"sources": [], "countries": []}
