"""Browser appliers for ATS platforms whose application forms are publicly reachable without an account."""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from playwright.async_api import Page, async_playwright

from src.applying.form_filler import captcha_visible, fill_form, human_pause, missing_required
from src.applying.question_answerer import Answerer
from src.utils import USER_AGENT

log = logging.getLogger(__name__)

SUCCESS = re.compile(
    r"thank(s| you) for (applying|your application|your interest)|application (has been |was )?(submitted|received|sent)|"
    r"we('ve| have) received your application|successfully (applied|submitted)|application complete",
    re.I,
)
VERIFICATION = re.compile(r"verification code|security code|verify your email|enter the code", re.I)
CLOSED = re.compile(r"no longer (accepting|available|open)|job (is )?(closed|not found)|position has been filled|"
                    r"this job (posting )?(has expired|is no longer)", re.I)
COOKIE_BUTTONS = ["#onetrust-accept-btn-handler", 'button:has-text("Accept all")', 'button:has-text("Accept All")',
                  'button:has-text("Accept cookies")', 'button:has-text("I agree")']
NEXT_BUTTONS = ['button:has-text("Next")', 'button:has-text("Continue")', 'button:has-text("Save and continue")']


@dataclass
class ApplyResult:
    status: str  # submitted | failed | dry_run
    confirmation: str | None = None
    error: str | None = None
    screenshot: str | None = None


class BaseApplier:
    ats = "generic"
    open_buttons: list[str] = []
    # Buttons whose text says "submit": only present on the last page of a multi-step form.
    final_buttons = ['button:has-text("Submit application")', 'button:has-text("Submit Application")',
                     'button:has-text("Submit")', 'input[type="submit"][value*="Submit" i]']
    # Text-specific selectors first; generic type=submit last because "Continue" buttons are often type=submit too.
    submit_buttons = [*final_buttons, 'button[type="submit"]', 'input[type="submit"]', 'button:has-text("Apply")']

    async def _visible(self, page: Page, selectors: list[str], timeout: int = 500) -> bool:
        for sel in selectors:
            try:
                if await page.locator(sel).first.is_visible(timeout=timeout):
                    return True
            except Exception:
                continue
        return False

    async def _is_final_page(self, page: Page) -> bool:
        if await self._visible(page, NEXT_BUTTONS):
            return False
        return await self._visible(page, [*self.final_buttons, 'button[type="submit"]', 'input[type="submit"]'])

    async def _click_first(self, page: Page, selectors: list[str], timeout: int = 1500) -> bool:
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.is_visible(timeout=timeout):
                    await loc.click()
                    return True
            except Exception:
                continue
        return False

    async def _shot(self, page: Page, path: Path) -> str:
        try:
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception:
            return ""

    async def _body(self, page: Page) -> str:
        try:
            return await page.inner_text("body", timeout=5000)
        except Exception:
            return ""

    code_fetcher = None  # async (ats, submitted_at) -> code | None; set by apply_in_browser

    async def _enter_code(self, page: Page, code: str) -> bool:
        """Single code field, or one box per character (typing moves to the next box)."""
        boxes = page.locator('input[autocomplete="one-time-code"], input[id*="security" i], input[name*="security" i],'
                             ' input[id*="code" i]:not([type="hidden"]), input[name*="code" i]:not([type="hidden"]),'
                             ' input[aria-label*="code" i], input[maxlength="1"]')
        count = await boxes.count()
        if not count:
            return False
        try:
            if count >= len(code):
                for i, ch in enumerate(code):
                    await boxes.nth(i).fill(ch, timeout=5000)
            else:
                await boxes.first.fill(code, timeout=5000)
        except Exception as exc:
            log.info("Could not enter security code: %s", exc)
            return False
        return True

    async def _wait_outcome(self, page: Page, before_body: str, before_url: str, seconds: int = 25) -> str:
        matches = lambda text: {m.group(0).lower() for m in SUCCESS.finditer(text)}  # noqa: E731
        already = matches(before_body)
        for _ in range(seconds):
            await page.wait_for_timeout(1000)
            body = await self._body(page)
            url_changed = page.url != before_url and re.search(r"thank|confirmation|success|submitted", page.url, re.I)
            if matches(body) - already or url_changed:
                return "success"
            if VERIFICATION.search(body):
                return "verification"
            if await captcha_visible(page):
                return "captcha"
        return "unknown"

    async def apply(self, page: Page, url: str, answerer: Answerer, resume: Path, dry_run: bool,
                    shot: Path) -> ApplyResult:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        if CLOSED.search(await self._body(page)):
            return ApplyResult("failed", error="job closed / no longer accepting applications", screenshot=await self._shot(page, shot))
        await self._click_first(page, COOKIE_BUTTONS, 800)
        if self.open_buttons and await self._click_first(page, self.open_buttons, 3000):
            await page.wait_for_timeout(3000)
        if await captcha_visible(page):
            return ApplyResult("failed", error="CAPTCHA challenge", screenshot=await self._shot(page, shot))

        filled: list[str] = []
        for _step in range(6):
            report = await fill_form(page, answerer, resume)
            filled += report.filled
            if report.missing:
                return ApplyResult("failed", error="unanswered required fields: " + "; ".join(report.missing[:6]),
                                   screenshot=await self._shot(page, shot))
            if await self._is_final_page(page):
                break
            if not await self._click_first(page, NEXT_BUTTONS, 800):
                break
            await page.wait_for_timeout(2500)

        if dry_run:
            return ApplyResult("dry_run", confirmation=f"dry run: filled {len(filled)} fields, not submitted",
                               screenshot=await self._shot(page, shot))
        await human_pause(1.0, 2.5)
        before_body, before_url = await self._body(page), page.url
        submitted_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        if not await self._click_first(page, self.submit_buttons, 2000):
            return ApplyResult("failed", error="submit button not found", screenshot=await self._shot(page, shot))

        outcome = await self._wait_outcome(page, before_body, before_url)
        screenshot = await self._shot(page, shot)
        if outcome == "success":
            return ApplyResult("submitted", confirmation=f"{self.ats}: confirmation page detected", screenshot=screenshot)
        if outcome == "verification" and self.code_fetcher:
            # Greenhouse emails a security code after submit: read it from Gmail and finish the application.
            code = await self.code_fetcher(self.ats, submitted_at)
            if code and await self._enter_code(page, code):
                before_body, before_url = await self._body(page), page.url
                await self._click_first(page, self.submit_buttons, 2000)
                outcome = await self._wait_outcome(page, before_body, before_url)
                screenshot = await self._shot(page, shot)
                if outcome == "success":
                    return ApplyResult("submitted", confirmation=f"{self.ats}: confirmed with emailed security code",
                                       screenshot=screenshot)
        if outcome == "verification":
            return ApplyResult("failed", error="email verification code required — check your Gmail and finish manually",
                               screenshot=screenshot)
        if outcome == "captcha":
            return ApplyResult("failed", error="CAPTCHA challenge after submit", screenshot=screenshot)
        missing = await missing_required(page)
        error = "validation errors: " + "; ".join(missing[:6]) if missing else "no confirmation detected after submit"
        return ApplyResult("failed", error=error, screenshot=screenshot)


class GreenhouseApplier(BaseApplier):
    ats = "greenhouse"
    open_buttons = ['button:has-text("Apply")', 'a:has-text("Apply for this job")']


class LeverApplier(BaseApplier):
    ats = "lever"
    final_buttons = ["#btn-submit", *BaseApplier.final_buttons]
    submit_buttons = ["#btn-submit", *BaseApplier.submit_buttons]


class AshbyApplier(BaseApplier):
    ats = "ashby"
    open_buttons = ['button:has-text("Apply for this Job")', 'a:has-text("Application")']


class SmartRecruitersApplier(BaseApplier):
    ats = "smartrecruiters"
    open_buttons = ['a:has-text("I\'m interested")', 'button:has-text("I\'m interested")', 'a:has-text("Apply")']


class WorkableApplier(BaseApplier):
    ats = "workable"
    open_buttons = ['a:has-text("Apply for this job")', 'button:has-text("Apply for this job")']


class PersonioApplier(BaseApplier):
    ats = "personio"
    open_buttons = ['button:has-text("Apply")', 'a:has-text("Apply for this position")', 'a[href*="#apply"]']


APPLIERS: dict[str, BaseApplier] = {
    a.ats: a for a in (GreenhouseApplier(), LeverApplier(), AshbyApplier(), SmartRecruitersApplier(),
                       WorkableApplier(), PersonioApplier())
}


async def apply_in_browser(ats: str, url: str, answerer: Answerer, resume: Path, *, dry_run: bool, headless: bool,
                           slow_mo: int, shot: Path, code_fetcher=None, account_email: str = "",
                           link_fetcher=None, on_account_created=None) -> ApplyResult:
    if ats == "workday" and ats not in APPLIERS:  # registered lazily: workday.py imports this module
        from src.applying.workday import WorkdayApplier

        APPLIERS["workday"] = WorkdayApplier()
    if ats not in APPLIERS:
        return ApplyResult("failed", error=f"no browser applier for '{ats}' (supported: {', '.join(APPLIERS)}); "
                                           f"remove it from apply.ats_enabled")
    applier = type(APPLIERS[ats])()  # fresh instance per application
    applier.code_fetcher = code_fetcher
    if ats == "workday":
        applier.email, applier.link_fetcher, applier.on_account_created = (account_email, link_fetcher,
                                                                           on_account_created)
    async with async_playwright() as pw:
        # Low-memory flags: small servers have a tiny /dev/shm and no GPU.
        browser = await pw.chromium.launch(headless=headless, slow_mo=slow_mo or None,
                                           args=["--disable-dev-shm-usage", "--disable-gpu"])
        try:
            context = await browser.new_context(user_agent=USER_AGENT, viewport={"width": 1366, "height": 900},
                                                locale="en-US")
            page = await context.new_page()
            page.set_default_timeout(10_000)  # default 30 s per failed action made one form take many minutes
            try:
                return await applier.apply(page, url, answerer, resume, dry_run, shot)
            except Exception as exc:
                log.exception("Browser apply crashed for %s", url)
                return ApplyResult("failed", error=f"{type(exc).__name__}: {str(exc)[:200]}",
                                   screenshot=await applier._shot(page, shot))
        finally:
            await browser.close()

