"""Workday (company.wdN.myworkdayjobs.com) auto-apply.

Workday needs a candidate account per company site. The agent creates one with your job-search Gmail and a strong
random password (stored in the local database, sent to you on Telegram once), opens the verification link from
Gmail when Workday asks for one, then fills the multi-step application with the shared form engine.

A Workday site that failed twice within 7 days is skipped (its jobs go to you) until the 7 days are over.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import secrets as pysecrets
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import Page

from src import db
from src.applying.ats_appliers import COOKIE_BUTTONS, CLOSED, ApplyResult, BaseApplier
from src.applying.form_filler import captcha_visible, fill_form, human_pause

log = logging.getLogger(__name__)

FAIL_LIMIT, FAIL_WINDOW = 2, dt.timedelta(days=7)

APPLY = ['[data-automation-id="adventureButton"]', 'a:has-text("Apply")', 'button:has-text("Apply")']
APPLY_MANUALLY = ['[data-automation-id="applyManually"]', 'a:has-text("Apply Manually")',
                  'button:has-text("Apply Manually")']
EMAIL = '[data-automation-id="email"], input[type="email"]'
PASSWORD = '[data-automation-id="password"]'
VERIFY_PASSWORD = '[data-automation-id="verifyPassword"]'
CREATE_CHECKBOX = '[data-automation-id="createAccountCheckbox"]'
CREATE_SUBMIT = ['[data-automation-id="createAccountSubmitButton"]', 'button:has-text("Create Account")']
SIGN_IN_LINK = ['[data-automation-id="signInLink"]', 'button:has-text("Sign In")', 'a:has-text("Sign In")']
SIGN_IN_SUBMIT = ['[data-automation-id="signInSubmitButton"]', 'button[type="submit"]:has-text("Sign In")',
                  'button:has-text("Sign In")']
CREATE_LINK = ['[data-automation-id="createAccountLink"]', 'button:has-text("Create Account")',
               'a:has-text("Create Account")']
NEXT = ['[data-automation-id="bottom-navigation-next-button"]', 'button:has-text("Save and Continue")',
        'button:has-text("Next")', 'button:has-text("Continue")']
SUBMIT = ['[data-automation-id="bottom-navigation-next-button"]:has-text("Submit")', 'button:has-text("Submit")']


# ---------- per-tenant failure tracking ----------
def host_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def blocked(host: str) -> bool:
    data = json.loads(db.get_setting(f"workday_failures:{host}", "{}") or "{}")
    first = data.get("first")
    if not first or db.utcnow() - dt.datetime.fromisoformat(first) > FAIL_WINDOW:
        return False
    return data.get("count", 0) >= FAIL_LIMIT


def record(host: str, ok: bool) -> None:
    key = f"workday_failures:{host}"
    if ok:
        db.set_setting(key, "{}")
        return
    data = json.loads(db.get_setting(key, "{}") or "{}")
    now = db.utcnow()
    if not data.get("first") or now - dt.datetime.fromisoformat(data["first"]) > FAIL_WINDOW:
        data = {"first": now.isoformat(), "count": 0}
    data["count"] += 1
    db.set_setting(key, json.dumps(data))


def new_password() -> str:
    """Meets Workday's usual rules: 8+ chars, upper, lower, digit, special."""
    return f"{pysecrets.token_urlsafe(12)}Aa9!"


class WorkdayApplier(BaseApplier):
    ats = "workday"
    final_buttons = SUBMIT
    submit_buttons = SUBMIT
    email = ""  # set by apply_in_browser: the job-search Gmail
    link_fetcher = None  # async (host, since) -> verification URL | None
    on_account_created = None  # async (host, email, password) -> None

    async def _fill(self, page: Page, selector: str, value: str) -> bool:
        loc = page.locator(selector).first
        try:
            if await loc.is_visible(timeout=1500):
                await loc.fill(value)
                return True
        except Exception:
            pass
        return False

    async def _sign_in(self, page: Page, account: db.AtsAccount) -> None:
        if not await page.locator(PASSWORD).first.is_visible(timeout=1500):
            await self._click_first(page, SIGN_IN_LINK, 1500)
            await page.wait_for_timeout(1500)
        await self._fill(page, EMAIL, account.email)
        await self._fill(page, PASSWORD, account.password)
        await self._click_first(page, SIGN_IN_SUBMIT, 2000)
        await page.wait_for_timeout(3000)

    async def _create_account(self, page: Page, host: str) -> db.AtsAccount | None:
        if not await page.locator(VERIFY_PASSWORD).first.is_visible(timeout=1500):
            await self._click_first(page, CREATE_LINK, 1500)
            await page.wait_for_timeout(1500)
        if not self.email:
            return None
        password = new_password()
        if not (await self._fill(page, EMAIL, self.email) and await self._fill(page, PASSWORD, password)
                and await self._fill(page, VERIFY_PASSWORD, password)):
            return None
        try:
            box = page.locator(CREATE_CHECKBOX).first
            if await box.is_visible(timeout=1000):
                await box.check(force=True)
        except Exception:
            pass
        created_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        if not await self._click_first(page, CREATE_SUBMIT, 2000):
            return None
        await page.wait_for_timeout(3000)
        account = db.AtsAccount.create(host=host, email=self.email, password=password)
        log.info("Workday account created on %s", host)
        if self.on_account_created:
            await self.on_account_created(host, self.email, password)
        body = await self._body(page)
        if "verify" in body.lower() and self.link_fetcher:
            link = await self.link_fetcher(host, created_at)
            if link:
                await page.goto(link, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(3000)
                account.verified = True
                account.save()
        return account

    async def _authenticate(self, page: Page, url: str, host: str) -> str | None:
        """Sign in or create the account. Returns an error, or None when the application form is reachable."""
        if not await page.locator(f"{EMAIL}, {PASSWORD}").first.is_visible(timeout=2000):
            return None  # some tenants let you apply without signing in
        account = db.AtsAccount.get_or_none(db.AtsAccount.host == host)
        if account is None:
            account = await self._create_account(page, host)
            if account is None:
                return "could not create a Workday account"
            if account.verified:  # we left the form to open the verification link: go back and sign in
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(2500)
                await self._click_first(page, APPLY, 2000)
                await self._click_first(page, APPLY_MANUALLY, 1500)
                await page.wait_for_timeout(2000)
            elif "verify" in (await self._body(page)).lower():
                # Verification email didn't arrive in time (or Gmail not configured); don't burn the failure quota.
                return "Workday account created — click the verification link in your Gmail inbox, then retry"
        if await page.locator(PASSWORD).first.is_visible(timeout=1500):
            await self._sign_in(page, account)
        if await page.locator(PASSWORD).first.is_visible(timeout=1500):
            body = (await self._body(page)).lower()
            return "Workday email not verified yet" if "verif" in body else "Workday sign-in failed"
        return None

    async def apply(self, page: Page, url: str, answerer, resume: Path, dry_run: bool, shot: Path) -> ApplyResult:
        host = host_of(url)
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        if CLOSED.search(await self._body(page)):
            return ApplyResult("failed", error="job closed / no longer accepting applications",
                               screenshot=await self._shot(page, shot))
        await self._click_first(page, COOKIE_BUTTONS, 800)
        if not await self._click_first(page, APPLY, 3000):
            return ApplyResult("failed", error="Workday Apply button not found", screenshot=await self._shot(page, shot))
        await page.wait_for_timeout(2500)
        if await self._click_first(page, APPLY_MANUALLY, 2000):  # optional on some tenants
            await page.wait_for_timeout(2500)
        if error := await self._authenticate(page, url, host):
            return ApplyResult("failed", error=error, screenshot=await self._shot(page, shot))
        if await captcha_visible(page):
            return ApplyResult("failed", error="CAPTCHA challenge", screenshot=await self._shot(page, shot))

        filled: list[str] = []
        for _step in range(8):  # My Information, Experience, Questions, Disclosures, Self Identify, Review
            report = await fill_form(page, answerer, resume)
            filled += report.filled
            if report.missing:
                return ApplyResult("failed", error="unanswered required fields: " + "; ".join(report.missing[:6]),
                                   screenshot=await self._shot(page, shot))
            if await self._visible(page, SUBMIT, 800):
                break
            if not await self._click_first(page, NEXT, 1500):
                break
            await page.wait_for_timeout(3000)

        if dry_run:
            return ApplyResult("dry_run", confirmation=f"dry run: Workday form filled ({len(filled)} fields)",
                               screenshot=await self._shot(page, shot))
        await human_pause(1.0, 2.0)
        before_body, before_url = await self._body(page), page.url
        if not await self._click_first(page, SUBMIT, 2000):
            return ApplyResult("failed", error="Workday submit button not found", screenshot=await self._shot(page, shot))
        outcome = await self._wait_outcome(page, before_body, before_url)
        screenshot = await self._shot(page, shot)
        if outcome == "success":
            return ApplyResult("submitted", confirmation="workday: application submitted", screenshot=screenshot)
        return ApplyResult("failed", error="CAPTCHA challenge after submit" if outcome == "captcha"
                           else "no confirmation detected after submit", screenshot=screenshot)
