"""Generic Playwright form engine shared by all ATS appliers.

Scans every visible field, derives its question label, answers it from the profile / answers.yaml / LLM,
uploads the resume, refuses to submit when a required field is unanswered or a CAPTCHA challenge is shown.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from dataclasses import dataclass
from pathlib import Path

from playwright.async_api import Page

from src.applying.question_answerer import Answerer, best_option

log = logging.getLogger(__name__)

SCAN_JS = r"""
() => {
  const textOf = (n) => (n ? (n.innerText || n.textContent || '') : '').trim();
  const els = Array.from(document.querySelectorAll('input, textarea, select'));
  const out = [];
  els.forEach((el, i) => {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) return;
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    let visible = rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
    if (!visible && (type === 'radio' || type === 'checkbox')) {
      const l = (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label');
      if (l) { const r = l.getBoundingClientRect(); visible = r.width > 0 && r.height > 0; }
    }
    el.setAttribute('data-ja-idx', String(i));
    let label = '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = textOf(l); }
    if (!label) { const l = el.closest('label'); if (l) label = textOf(l); }
    if (!label && el.getAttribute('aria-labelledby')) {
      label = el.getAttribute('aria-labelledby').split(/\s+/).map(id => textOf(document.getElementById(id))).join(' ');
    }
    if (!label) label = el.getAttribute('aria-label') || '';
    if (!label) {
      let p = el.parentElement;
      for (let d = 0; d < 4 && p && !label; d++, p = p.parentElement) {
        const l = p.querySelector('label, legend, [class*="label"], [class*="question"]');
        if (l && !l.contains(el)) label = textOf(l);
      }
    }
    if (!label) label = el.getAttribute('placeholder') || el.name || '';
    let group = '';
    if (type === 'radio' || type === 'checkbox') {
      const fs = el.closest('fieldset, [role="radiogroup"], [role="group"]');
      if (fs) { const lg = fs.querySelector('legend, [class*="label"], [class*="question"]'); group = lg ? textOf(lg) : ''; }
    }
    const required = el.required || el.getAttribute('aria-required') === 'true' || /[*✱]\s*$/.test(label) || /[*✱]\s*$/.test(group);
    out.push({
      idx: i, tag: el.tagName.toLowerCase(), type, name: el.name || '', id: el.id || '',
      label: label.slice(0, 300), group: group.slice(0, 300), required, visible,
      value: (type === 'checkbox' || type === 'radio') ? (el.checked ? '1' : '') : (el.value || ''),
      role: el.getAttribute('role') || '', hasFile: type === 'file' ? (el.files && el.files.length > 0) : false,
      options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => o.text.trim()).filter(Boolean) : [],
    });
  });
  return out;
}
"""

CAPTCHA_SELECTORS = [
    'iframe[src*="recaptcha/api2/bframe"]',
    'iframe[src*="recaptcha/enterprise/bframe"]',
    'iframe[src*="hcaptcha.com"][src*="frame=challenge"]',
    'iframe[src*="hcaptcha.com"][src*="frame=checkbox"]',
    'iframe[src*="challenges.cloudflare.com"]',
]
_RESUME = re.compile(r"resume|cv\b|curriculum", re.I)
_COVER = re.compile(r"cover", re.I)
_CONSENT = re.compile(r"agree|consent|acknowledge|privacy|terms|accept|confirm|certify|gdpr", re.I)
_MARKETING = re.compile(r"newsletter|marketing|promotional|future (job|opportunit)|talent (community|pool)", re.I)


@dataclass
class FillReport:
    filled: list[str]
    missing: list[str]


async def human_pause(lo: float = 0.4, hi: float = 1.4) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def captcha_visible(page: Page) -> bool:
    for frame_selector in CAPTCHA_SELECTORS:
        for loc in await page.locator(frame_selector).all():
            try:
                box = await loc.bounding_box()
            except Exception:
                box = None
            if box and box["width"] > 60 and box["height"] > 60:
                return True
    anchor = page.locator('iframe[src*="recaptcha"][src*="anchor"]:not([src*="size=invisible"])')
    for loc in await anchor.all():
        box = await loc.bounding_box()
        if box and box["width"] > 100 and box["height"] > 30:
            return True
    return False


async def scan(page: Page) -> list[dict]:
    return await page.evaluate(SCAN_JS)


def _question(field: dict) -> str:
    if field["type"] in ("radio", "checkbox") and field["group"]:
        return field["group"]
    return field["label"]


async def _fill_combobox(page: Page, loc, answer: str) -> bool:
    await loc.click()
    await loc.fill("")
    await loc.type(answer[:40], delay=40)
    await page.wait_for_timeout(900)
    options = page.locator('[role="option"]')
    count = await options.count()
    if not count:
        await loc.press("Enter")
        return True
    texts = [((await options.nth(i).inner_text()) or "").strip() for i in range(min(count, 30))]
    chosen = best_option(answer, texts) or texts[0]
    await options.nth(texts.index(chosen)).click()
    return True


_LOCATION = re.compile(r"location|city|where .* (based|located)", re.I)
# Suggestion lists of location autocompletes (Lever, Google Places, jQuery UI, generic ARIA listboxes).
_SUGGESTIONS = '[role="option"], .dropdown-location, .dropdown-results li, .pac-item, .ui-menu-item, .autocomplete-suggestion'


async def _type_and_pick_suggestion(page: Page, loc, answer: str) -> None:
    """Location fields are often autocompletes that only accept a value picked from their list (Lever clears
    free text on blur, leaving the required hidden field empty). Type like a person, then pick a suggestion."""
    await loc.click()
    await loc.fill("")
    city = answer.split(",")[0].strip()
    await loc.type(city, delay=60)
    await page.wait_for_timeout(1500)
    options = page.locator(_SUGGESTIONS)
    visible = [options.nth(i) for i in range(min(await options.count(), 15)) if await options.nth(i).is_visible()]
    if not visible:
        await loc.fill(answer)  # plain text field
        return
    texts = [((await o.inner_text()) or "").strip() for o in visible]
    chosen = best_option(answer, texts) or best_option(city, texts) or texts[0]
    await visible[texts.index(chosen)].click()


async def fill_form(page: Page, answerer: Answerer, resume: Path) -> FillReport:
    filled: list[str] = []
    fields = await scan(page)

    file_fields = [f for f in fields if f["type"] == "file"]
    resume_field = next((f for f in file_fields if _RESUME.search(f"{f['label']} {f['name']} {f['id']}")), None)
    if not resume_field and file_fields and not _COVER.search(f"{file_fields[0]['label']} {file_fields[0]['name']}"):
        resume_field = file_fields[0]
    if resume_field:
        await page.locator(f'[data-ja-idx="{resume_field["idx"]}"]').set_input_files(str(resume))
        filled.append("resume")
        await page.wait_for_timeout(2500)
        fields = await scan(page)

    radios_done: set[str] = set()
    for f in fields:
        if not f["visible"] or f["type"] == "file":
            continue
        loc = page.locator(f'[data-ja-idx="{f["idx"]}"]')
        question = _question(f)
        try:
            if f["type"] == "radio":
                key = f["name"] or question
                if key in radios_done:
                    continue
                radios_done.add(key)
                group = [g for g in fields if g["type"] == "radio" and (g["name"] or _question(g)) == key and g["visible"]]
                if any(g["value"] for g in group):
                    continue
                answer = await answerer.answer(question, "single choice", [g["label"] for g in group], f["required"])
                target = next((g for g in group if g["label"] == answer), None)
                if target:
                    await page.locator(f'[data-ja-idx="{target["idx"]}"]').check(force=True)
                    filled.append(question)
            elif f["type"] == "checkbox":
                if f["value"]:
                    continue
                label = f["label"]
                # Consent boxes are ticked; mixed consent+marketing boxes only when the form requires them.
                # Never blindly tick other required boxes: they can be attestations ("I hold a work permit").
                if _CONSENT.search(label) and (f["required"] or not _MARKETING.search(label)):
                    await loc.check(force=True)
                    filled.append(label)
                elif f["required"] and f["group"]:
                    answer = await answerer.answer(f["group"], "multiple choice", [label], True)
                    if answer == label:
                        await loc.check(force=True)
                        filled.append(f["group"])
            elif f["tag"] == "select":
                if f["value"] and not re.match(r"^(select|choose|--|please)", f["value"], re.I):
                    continue
                answer = await answerer.answer(question, "single choice", f["options"], f["required"])
                if answer:
                    await loc.select_option(label=answer)
                    filled.append(question)
            elif f["role"] == "combobox" or (await loc.get_attribute("aria-autocomplete")):
                if f["value"]:
                    continue
                answer = await answerer.answer(question, "single choice (searchable dropdown)", [], f["required"])
                if answer and await _fill_combobox(page, loc, answer):
                    filled.append(question)
            else:
                if f["value"]:
                    continue
                kind = "long text" if f["tag"] == "textarea" else f["type"]
                answer = await answerer.answer(question, kind, [], f["required"])
                if answer:
                    if _LOCATION.search(question):
                        await _type_and_pick_suggestion(page, loc, answer)
                    else:
                        await loc.fill(answer)
                    filled.append(question)
            await human_pause(0.2, 0.8)
        except Exception as exc:
            (log.warning if f["required"] else log.debug)("Could not fill '%s' (required=%s): %s",
                                                          question, f["required"], exc)

    return FillReport(filled, await missing_required(page))


async def missing_required(page: Page) -> list[str]:
    missing = []
    groups: dict[str, list[dict]] = {}
    for f in await scan(page):
        if not f["required"]:
            continue
        if f["type"] == "radio" or (f["type"] == "checkbox" and f["group"]):
            groups.setdefault(f["name"] or _question(f), []).append(f)
        elif f["type"] == "file":
            if not f["hasFile"] and f["visible"]:
                missing.append(f["label"] or "file upload")
        elif f["visible"] and not f["value"]:
            missing.append(_question(f) or f["name"])
    for key, items in groups.items():
        if any(i["visible"] for i in items) and not any(i["value"] for i in items):
            missing.append(_question(items[0]) or key)
    return [re.sub(r"\s+", " ", m).strip()[:80] for m in missing]
