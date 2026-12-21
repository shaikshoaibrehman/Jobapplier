"""Generic Playwright form engine shared by all ATS appliers.

Fills one field at a time and re-scans the page after each, because modern ATS forms (React) re-render and
replace elements while you fill them. Handles custom dropdowns (react-select), grid questions, shadow-DOM
components (SmartRecruiters), autocompletes, and refuses to submit when a required field is unanswered or a
CAPTCHA challenge is really shown.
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

ACTION_TIMEOUT_MS = 5000  # a field that can't be clicked in 5 s won't work in 30 s either
MAX_FIELD_ATTEMPTS = 80

SCAN_JS = r"""
() => {
  const textOf = (n) => (n ? (n.innerText || n.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('input, textarea, select').forEach(el => all.push(el));
    root.querySelectorAll('*').forEach(n => { if (n.shadowRoot) walk(n.shadowRoot); });  // web components
  };
  walk(document);
  const out = [];
  all.forEach((el, i) => {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) return;
    const root = el.getRootNode();
    const q = (sel) => (root.querySelector ? root.querySelector(sel) : null) || document.querySelector(sel);
    const byId = (id) => (root.getElementById ? root.getElementById(id) : null) || document.getElementById(id);
    const labelEl = el.id ? q(`label[for="${CSS.escape(el.id)}"]`) : null;
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    let visible = rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
    if (!visible && (type === 'radio' || type === 'checkbox')) {
      const l = labelEl || el.closest('label');
      if (l) { const r = l.getBoundingClientRect(); visible = r.width > 0 && r.height > 0; }
    }
    el.setAttribute('data-ja-idx', String(i));
    let label = labelEl ? textOf(labelEl) : '';
    if (!label) { const l = el.closest('label'); if (l) label = textOf(l); }
    if (!label && el.getAttribute('aria-labelledby')) {
      label = el.getAttribute('aria-labelledby').split(/\s+/).map(id => textOf(byId(id))).join(' ');
    }
    if (!label) label = el.getAttribute('aria-label') || '';
    if (!label && root.host) label = root.host.getAttribute('label') || root.host.getAttribute('aria-label') || '';
    const placeholderLike = (t) => /^(select|choose|search)\b|^\.\.\.$/i.test(t || '');
    if (placeholderLike(label)) label = '';  // "Select..." is a dropdown placeholder, not the question
    if (!label) {
      let p = el.parentElement || (root.host ? root.host.parentElement : null);
      for (let d = 0; d < 6 && p && !label; d++, p = p.parentElement) {
        for (const l of p.querySelectorAll('label, legend, [class*="label"], [class*="question"]')) {
          const t = textOf(l);
          if (!l.contains(el) && t && !placeholderLike(t)) { label = t; break; }
        }
      }
    }
    if (!label) label = el.getAttribute('placeholder') || el.name || '';
    let group = '';
    let colHeader = '';
    if (type === 'radio' || type === 'checkbox') {
      const fs = el.closest('fieldset, [role="radiogroup"], [role="group"]');
      if (fs) { const lg = fs.querySelector('legend, [class*="label"], [class*="question"]'); group = lg ? textOf(lg) : ''; }
      const cell = el.closest('td, th');
      if (cell) {  // grid question: option name is the column header, question is the row's first cell
        const table = cell.closest('table');
        const head = table && (table.tHead ? table.tHead.rows[0] : table.rows[0]);
        if (head && head.cells[cell.cellIndex]) colHeader = textOf(head.cells[cell.cellIndex]);
        const row = cell.closest('tr');
        if (row && row.cells[0] && row.cells[0] !== cell) group = textOf(row.cells[0]) || group;
      }
      // An option's own label is its label element; never a distant label found by walking up the page.
      if (!(labelEl || el.closest('label'))) label = colHeader || el.getAttribute('aria-label') || el.value || '';
    }
    const role = el.getAttribute('role') || '';
    let value = (type === 'checkbox' || type === 'radio') ? (el.checked ? '1' : '') : (el.value || '');
    const combo = role === 'combobox' || !!el.getAttribute('aria-autocomplete');
    if (!value && combo) {  // react-select shows the chosen value in a sibling div and empties the input
      let c = el.parentElement;
      for (let d = 0; d < 6 && c && !value; d++, c = c.parentElement) {
        // stop before a container that also holds another dropdown, or we'd read that one's value
        if (c.querySelectorAll('input[role="combobox"], input[aria-autocomplete]').length > 1) break;
        const sv = c.querySelector('[class*="single-value"], [class*="singleValue"], [class*="multi-value"], [class*="multiValue"]');
        if (sv) value = textOf(sv);
      }
    }
    const required = el.required || el.getAttribute('aria-required') === 'true' || /[*✱]\s*$/.test(label) || /[*✱]\s*$/.test(group);
    out.push({
      idx: i, tag: el.tagName.toLowerCase(), type, name: el.name || '', id: el.id || '',
      label: label.slice(0, 300), group: group.slice(0, 300), colHeader: colHeader.slice(0, 100), required, visible,
      value, role, combo, hasFile: type === 'file' ? (el.files && el.files.length > 0) : false,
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
_PLACEHOLDER = re.compile(r"^(select|choose|--|please|\s*$)", re.I)
_LOCATION = re.compile(r"location|city|where .* (based|located)", re.I)
_OPTIONS = '[role="option"]'
# Suggestion lists of location autocompletes (Lever, Google Places, jQuery UI, generic ARIA listboxes).
_SUGGESTIONS = '[role="option"], .dropdown-location, .dropdown-results li, .pac-item, .ui-menu-item, .autocomplete-suggestion'


@dataclass
class FillReport:
    filled: list[str]
    missing: list[str]


async def human_pause(lo: float = 0.4, hi: float = 1.4) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def _on_screen(loc) -> bool:
    """Visible to the user, not just present: reCAPTCHA keeps its challenge frame hidden or off-screen until it
    actually challenges, so a mere bounding box is not a CAPTCHA."""
    try:
        if not await loc.is_visible():
            return False
        box = await loc.bounding_box()
    except Exception:
        return False
    return bool(box) and box["width"] > 60 and box["height"] > 60 and box["y"] > -500 and box["x"] > -500


async def captcha_visible(page: Page) -> bool:
    for frame_selector in CAPTCHA_SELECTORS:
        for loc in await page.locator(frame_selector).all():
            if await _on_screen(loc):
                return True
    for loc in await page.locator('iframe[src*="recaptcha"][src*="anchor"]:not([src*="size=invisible"])').all():
        try:
            box = await loc.bounding_box() if await loc.is_visible() else None
        except Exception:
            box = None
        if box and box["width"] > 100 and box["height"] > 30:
            return True
    return False


async def scan(page: Page) -> list[dict]:
    return await page.evaluate(SCAN_JS)


def _question(field: dict) -> str:
    if field["type"] in ("radio", "checkbox") and field["group"]:
        return field["group"]
    return field["label"]


def _option_label(field: dict) -> str:
    label = field["label"].strip()
    if field["colHeader"] and (not label or label == field["group"]):
        return field["colHeader"]
    return label


def _key(field: dict) -> str:
    if field["type"] == "radio":
        return f"radio|{field['name'] or _question(field)}"
    return f"{field['tag']}|{field['type']}|{field['name']}|{field['id']}|{field['label']}"


def _needs_value(field: dict, fields: list[dict]) -> bool:
    if not field["visible"] or field["type"] == "file":
        return False
    if field["type"] == "radio":
        key = field["name"] or _question(field)
        return not any(g["value"] for g in fields if g["type"] == "radio" and (g["name"] or _question(g)) == key)
    if field["tag"] == "select":
        return not field["value"] or bool(_PLACEHOLDER.match(field["value"]))
    return not field["value"]


async def _click(loc) -> None:
    """Custom widgets often put an overlay over the real input; a normal click then waits for ever."""
    try:
        await loc.click(timeout=ACTION_TIMEOUT_MS // 2)
    except Exception:
        await loc.click(force=True, timeout=ACTION_TIMEOUT_MS)


async def _clear(page: Page, loc) -> None:
    """Empty a combobox's search text before typing, so we never filter on "ReactPython"."""
    try:
        await loc.fill("", timeout=ACTION_TIMEOUT_MS)
    except Exception:  # some widgets refuse fill(); clear the focused input by keyboard instead
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")


async def _visible_texts(page: Page, selector: str) -> list[str]:
    return await page.locator(selector).evaluate_all(
        "els => els.filter(e => e.offsetParent !== null || e.getClientRects().length)"
        ".map(e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim())")


async def _click_option(page: Page, selector: str, text: str) -> bool:
    options = page.locator(selector)
    for i in range(min(await options.count(), 400)):
        opt = options.nth(i)
        if ((await opt.inner_text(timeout=ACTION_TIMEOUT_MS)) or "").replace("\n", " ").strip() == text:
            await opt.click(timeout=ACTION_TIMEOUT_MS)
            return True
    return False


async def _fill_combobox(page: Page, loc, question: str, answerer: Answerer, required: bool) -> str | None:
    """Open the dropdown, read its real options, pick the best answer; type to filter only when needed."""
    await _click(loc)
    await page.wait_for_timeout(600)
    texts = [t for t in await _visible_texts(page, _OPTIONS) if t]
    if not texts:  # async search box (e.g. location): type first, then pick
        answer = await answerer.answer(question, "single choice (searchable dropdown)", [], required)
        if not answer:
            await page.keyboard.press("Escape")
            return None
        await _clear(page, loc)
        await page.keyboard.type(answer.split(",")[0][:40], delay=40)
        await page.wait_for_timeout(1200)
        texts = [t for t in await _visible_texts(page, _OPTIONS) if t]
        if not texts:
            await page.keyboard.press("Enter")
            return answer
        choice = best_option(answer, texts) or texts[0]
    else:
        choice = await answerer.answer(question, "single choice", texts, required)
        if not choice:
            await page.keyboard.press("Escape")
            return None
    if not await _click_option(page, _OPTIONS, choice):
        await _clear(page, loc)
        await page.keyboard.type(choice[:40], delay=30)  # long/virtualised list: filter, then pick
        await page.wait_for_timeout(800)
        filtered = [t for t in await _visible_texts(page, _OPTIONS) if t]
        target = best_option(choice, filtered) if filtered else None
        if not (target and await _click_option(page, _OPTIONS, target)):
            await page.keyboard.press("Enter")
    return choice


async def _type_and_pick_suggestion(page: Page, loc, answer: str) -> None:
    """Location fields are often autocompletes that only accept a value picked from their list (Lever clears
    free text on blur, leaving the required hidden field empty). Type like a person, then pick a suggestion."""
    await _click(loc)
    await loc.fill("", timeout=ACTION_TIMEOUT_MS)
    city = answer.split(",")[0].strip()
    await loc.press_sequentially(city, delay=60, timeout=ACTION_TIMEOUT_MS * 3)
    await page.wait_for_timeout(1500)
    texts = await _visible_texts(page, _SUGGESTIONS)
    if not any(texts):
        await loc.fill(answer, timeout=ACTION_TIMEOUT_MS)  # plain text field
        return
    chosen = best_option(answer, [t for t in texts if t]) or best_option(city, [t for t in texts if t]) or texts[0]
    await _click_option(page, _SUGGESTIONS, chosen)


async def _check(page: Page, loc, field: dict) -> None:
    """Styled checkboxes/radios hide the real input; if checking it does nothing, click its label instead."""
    try:
        await loc.check(force=True, timeout=ACTION_TIMEOUT_MS)
        return
    except Exception:
        pass
    label = page.locator(f'label[for="{field["id"]}"]') if field["id"] else loc.locator("xpath=ancestor::label[1]")
    if await label.count():
        await label.first.click(timeout=ACTION_TIMEOUT_MS)
    else:
        await loc.dispatch_event("click")


async def _fill_one(page: Page, f: dict, fields: list[dict], answerer: Answerer) -> str | None:
    loc = page.locator(f'[data-ja-idx="{f["idx"]}"]')
    question = _question(f)
    if f["type"] == "radio":
        key = f["name"] or question
        group = [g for g in fields if g["type"] == "radio" and (g["name"] or _question(g)) == key and g["visible"]]
        labels = [_option_label(g) for g in group]
        answer = await answerer.answer(question, "single choice", labels, f["required"])
        target = next((g for g in group if _option_label(g) == answer), None)
        if target:
            await _check(page, page.locator(f'[data-ja-idx="{target["idx"]}"]'), target)
            return question
        return None
    if f["type"] == "checkbox":
        label = f["label"]
        # Consent boxes are ticked; mixed consent+marketing boxes only when the form requires them.
        # Never blindly tick other required boxes: they can be attestations ("I hold a work permit").
        if _CONSENT.search(label) and (f["required"] or not _MARKETING.search(label)):
            await _check(page, loc, f)
            return label
        if f["required"] and f["group"]:
            if await answerer.answer(f["group"], "multiple choice", [label], True) == label:
                await _check(page, loc, f)
                return f["group"]
        return None
    if f["tag"] == "select":
        answer = await answerer.answer(question, "single choice", f["options"], f["required"])
        if answer:
            await loc.select_option(label=answer, timeout=ACTION_TIMEOUT_MS)
            return question
        return None
    if f["combo"]:
        return question if await _fill_combobox(page, loc, question, answerer, f["required"]) else None
    kind = "long text" if f["tag"] == "textarea" else f["type"]
    answer = await answerer.answer(question, kind, [], f["required"])
    if not answer:
        return None
    if _LOCATION.search(question):
        await _type_and_pick_suggestion(page, loc, answer)
    else:
        await loc.fill(answer, timeout=ACTION_TIMEOUT_MS)
    return question


async def fill_form(page: Page, answerer: Answerer, resume: Path) -> FillReport:
    filled: list[str] = []
    fields = await scan(page)
    file_fields = [f for f in fields if f["type"] == "file"]
    resume_field = next((f for f in file_fields if _RESUME.search(f"{f['label']} {f['name']} {f['id']}")), None)
    if not resume_field and file_fields and not _COVER.search(f"{file_fields[0]['label']} {file_fields[0]['name']}"):
        resume_field = file_fields[0]
    if resume_field and not resume_field["hasFile"]:
        await page.locator(f'[data-ja-idx="{resume_field["idx"]}"]').set_input_files(str(resume))
        filled.append("resume")
        await page.wait_for_timeout(2500)

    attempted: set[str] = set()
    for _ in range(MAX_FIELD_ATTEMPTS):
        fields = await scan(page)  # fresh every time: React re-renders replace elements while filling
        f = next((f for f in fields if _key(f) not in attempted and _needs_value(f, fields)), None)
        if f is None:
            break
        attempted.add(_key(f))
        try:
            if done := await _fill_one(page, f, fields, answerer):
                filled.append(done)
            await human_pause(0.2, 0.6)
        except Exception as exc:
            (log.warning if f["required"] else log.debug)("Could not fill '%s' (required=%s): %s",
                                                          _question(f), f["required"], str(exc).splitlines()[0])
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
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
        elif f["visible"] and (not f["value"] or (f["tag"] == "select" and _PLACEHOLDER.match(f["value"]))):
            missing.append(_question(f) or f["name"])
    for key, items in groups.items():
        if any(i["visible"] for i in items) and not any(i["value"] for i in items):
            missing.append(_question(items[0]) or key)
    return list(dict.fromkeys(re.sub(r"\s+", " ", m).strip()[:80] for m in missing))
