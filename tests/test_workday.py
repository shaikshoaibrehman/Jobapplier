"""Workday: URL detection, account creation + multi-step form (local HTML imitation), failure counter,
verification-link extraction. No network."""
import asyncio

import pytest

from src import db
from src.applying import workday
from src.applying.question_answerer import Answerer
from src.ats import application_url, detect_ats
from src.outreach import mailbox

WORKDAY_HTML = r"""<html><body><div id="app"></div>
<script>
  const app = document.getElementById('app');
  const show = (html) => { app.innerHTML = html; };
  const step = {
    job: () => show('<h1>Python Engineer</h1><a data-automation-id="adventureButton" href="#" onclick="step.choose();return false">Apply</a>'),
    choose: () => show('<a data-automation-id="applyManually" href="#" onclick="step.create();return false">Apply Manually</a>'),
    create: () => show(`<h2>Create Account</h2>
      <label for="e">Email Address*</label><input id="e" data-automation-id="email" type="email" required>
      <label for="p">Password*</label><input id="p" data-automation-id="password" type="password" required>
      <label for="v">Verify New Password*</label><input id="v" data-automation-id="verifyPassword" type="password" required>
      <input type="checkbox" data-automation-id="createAccountCheckbox" id="c"><label for="c">I agree</label>
      <button data-automation-id="createAccountSubmitButton" onclick="step.created()">Create Account</button>`),
    created: () => {
      const p = document.getElementById('p').value, v = document.getElementById('v').value;
      window.account = {email: document.getElementById('e').value, ok: p === v && p.length >= 8};
      step.info();
    },
    info: () => show(`<h2>My Information</h2>
      <label for="fn">Given Name(s)*</label><input id="fn" required>
      <label for="cv">Resume/CV</label><input id="cv" type="file">
      <button data-automation-id="bottom-navigation-next-button" onclick="step.review()">Save and Continue</button>`),
    review: () => { window.firstName = document.getElementById('fn').value;
      show('<h2>Review</h2><button data-automation-id="bottom-navigation-next-button" onclick="step.done()">Submit</button>'); },
    done: () => show('<h1>Application Submitted</h1><p>Thanks for applying!</p>'),
  };
  step.job();
</script></body></html>"""


def test_detect_workday_hosts():
    ref = detect_ats("https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/Berlin/Python-Engineer_R123?src=li")
    assert ref == ("workday", "acme.wd3.myworkdayjobs.com", "en-US/Careers/job/Berlin/Python-Engineer_R123")
    assert detect_ats("https://acme.myworkdayjobs.com/External/job/London/Dev_JR-1").token == "acme.myworkdayjobs.com"
    assert detect_ats("https://acme.wd5.myworkdayjobs.com/x/job/y").token == "acme.wd5.myworkdayjobs.com"
    assert application_url("workday", ref.token, ref.job_id).startswith("https://acme.wd3.myworkdayjobs.com/en-US/")


def test_workday_account_and_steps(memdb, prof, answers, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    page_file = tmp_path / "workday.html"
    page_file.write_text(WORKDAY_HTML, encoding="utf-8")
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF-1.4")
    created = []

    async def on_created(host, email, password):
        created.append((email, password))

    async def run():
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            page.set_default_timeout(10_000)
            applier = workday.WorkdayApplier()
            applier.email, applier.on_account_created = "me@gmail.com", on_created
            result = await applier.apply(page, page_file.as_uri(), Answerer(prof, answers, None, False), resume,
                                         False, tmp_path / "s.png")
            state = await page.evaluate("() => [window.account, window.firstName]")
            await browser.close()
            return result, state

    result, (account, first_name) = asyncio.run(run())
    assert result.status == "submitted", result.error
    assert account == {"email": "me@gmail.com", "ok": True} and first_name == prof.first_name
    saved = db.AtsAccount.get()
    assert saved.email == "me@gmail.com" and created == [("me@gmail.com", saved.password)]


def test_failure_counter_blocks_after_two(memdb):
    host = "acme.wd3.myworkdayjobs.com"
    assert not workday.blocked(host)
    workday.record(host, ok=False)
    assert not workday.blocked(host)
    workday.record(host, ok=False)
    assert workday.blocked(host)
    workday.record(host, ok=True)
    assert not workday.blocked(host)


def test_password_rules():
    pw = workday.new_password()
    assert len(pw) >= 12 and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw) and "!" in pw


def test_verification_link_picked():
    body = ("Hi, please verify your account: https://acme.wd3.myworkdayjobs.com/en-US/Careers/activate/abc123?x=1 .\n"
            "Unsubscribe: https://www.workday.com/unsubscribe")
    assert mailbox.pick_verification_link(body, "acme") == \
        "https://acme.wd3.myworkdayjobs.com/en-US/Careers/activate/abc123?x=1"
    assert mailbox.pick_verification_link("no links here", "acme") is None
