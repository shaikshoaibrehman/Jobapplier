"""Job-alert emails -> jobs."""
from src.sources import alert_emails

LINKEDIN = """<table><tr><td>
<a href="https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=x&amp;refId=y">Senior Python Engineer</a>
<p>Acme GmbH · Berlin, Germany</p></td></tr>
<tr><td><a href="https://www.linkedin.com/comm/jobs/view/4099999999/">Backend Developer</a><p>Beta BV · Amsterdam</p></td></tr>
<tr><td><a href="https://www.linkedin.com/comm/jobs/search">See all jobs</a></td></tr></table>"""


def test_linkedin_alert_parsed():
    jobs = alert_emails.parse_alert(LINKEDIN)
    assert [(j.title, j.company, j.location, j.url) for j in jobs] == [
        ("Senior Python Engineer", "Acme GmbH", "Berlin, Germany", "https://www.linkedin.com/jobs/view/4012345678"),
        ("Backend Developer", "Beta BV", "Amsterdam", "https://www.linkedin.com/jobs/view/4099999999")]
    assert jobs[0].source == "linkedin_alert"


def test_non_job_links_ignored():
    assert alert_emails.parse_alert('<a href="https://www.linkedin.com/feed">Home</a>') == []


def test_titles_containing_view_or_apply_are_kept():
    html = ('<a href="https://www.linkedin.com/comm/jobs/view/4011111111/">Code Review Engineer</a><p>Acme · Berlin</p>'
            '<a href="https://www.linkedin.com/comm/jobs/view/4022222222/">Applied AI Engineer</a><p>Beta · London</p>'
            '<a href="https://www.linkedin.com/comm/jobs/view/4033333333/">View all jobs</a>')
    assert [j.title for j in alert_emails.parse_alert(html)] == ["Code Review Engineer", "Applied AI Engineer"]
