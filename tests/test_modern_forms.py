"""Browser tests reproducing the live failures: React dropdowns (Greenhouse), grid questions (Lever),
shadow-DOM components (SmartRecruiters), and reCAPTCHA's hidden frame wrongly treated as a CAPTCHA (Ashby)."""
import asyncio

import pytest

from src.applying.ats_appliers import BaseApplier
from src.applying.question_answerer import Answerer

MODERN_FORM = r"""<html><body>
<!-- reCAPTCHA loads its challenge frame hidden; it is not a CAPTCHA until shown -->
<div style="visibility:hidden;position:absolute;top:-10000px">
  <iframe src="data:text/html,x#recaptcha/api2/bframe" width="400" height="580"></iframe></div>
<form id="f">
  <label for="fn">First Name*</label><input id="fn" required>

  <!-- react-select style dropdowns: overlay intercepts clicks, input is emptied after choosing -->
  <div class="field"><label id="country-label" for="country">Country*</label>
    <div class="select__control" style="position:relative">
      <div class="select__placeholder" style="position:absolute;inset:0;background:#fff">Select...</div>
      <div class="select__single-value"></div>
      <input id="country" role="combobox" aria-required="true" aria-labelledby="country-label" style="width:200px">
    </div></div>
  <div class="field"><label id="auth-label" for="auth">Are you legally authorized to work in the country you are applying to?*</label>
    <div class="select__control" style="position:relative">
      <div class="select__placeholder" style="position:absolute;inset:0;background:#fff">Select...</div>
      <div class="select__single-value"></div>
      <input id="auth" role="combobox" aria-required="true" aria-labelledby="auth-label" style="width:200px">
    </div></div>
  <div id="menu" role="listbox" style="display:none"></div>

  <div class="field"><label for="emp">Most Recent Employer*</label><input id="emp" required></div>

  <!-- Lever style language grid: option names are column headers -->
  <table><thead><tr><th></th><th>None</th><th>Fluent</th></tr></thead><tbody>
    <tr><td>English (ENG) ✱</td><td><input type="radio" name="en" value="0" required></td>
        <td><input type="radio" name="en" value="2"></td></tr>
    <tr><td>Spanish (SPA) ✱</td><td><input type="radio" name="es" value="0" required></td>
        <td><input type="radio" name="es" value="2"></td></tr>
  </tbody></table>

  <!-- SmartRecruiters style web component with its input in a shadow root -->
  <sr-input id="srphone" label="Phone number"></sr-input>

  <button type="submit">Submit application</button>
</form>
<script>
  customElements.define('sr-input', class extends HTMLElement {
    connectedCallback() {
      const s = this.attachShadow({mode: 'open'});
      s.innerHTML = '<input id="inner" required aria-label="Phone number">';
    }
  });
  const OPTIONS = {country: ['Germany', 'India', 'United States'], auth: ['Yes', 'No']};
  const menu = document.getElementById('menu');
  let active = null;
  for (const id of Object.keys(OPTIONS)) {
    const input = document.getElementById(id);
    const control = input.parentElement;
    control.addEventListener('mousedown', (e) => {   // clicking the overlay opens the menu, like react-select
      active = id;
      menu.innerHTML = OPTIONS[id].map(o => `<div role="option">${o}</div>`).join('');
      menu.style.display = 'block';
      menu.querySelectorAll('[role=option]').forEach(opt => opt.addEventListener('click', () => {
        const ctl = document.getElementById(active).parentElement;
        ctl.querySelector('.select__single-value').textContent = opt.textContent;
        ctl.querySelector('.select__placeholder').style.display = 'none';
        document.getElementById(active).value = '';   // react-select empties its input after choosing
        menu.style.display = 'none';
      }));
    });
  }
  document.getElementById('f').addEventListener('submit', e => {
    e.preventDefault();
    const sv = id => document.getElementById(id).parentElement.querySelector('.select__single-value').textContent;
    const radio = n => (document.querySelector(`input[name=${n}]:checked`) || {}).value;
    const phone = document.getElementById('srphone').shadowRoot.getElementById('inner').value;
    const ok = sv('country') === 'India' && sv('auth') === 'No' && radio('en') === '2' && radio('es') === '0'
      && document.getElementById('emp').value === 'Deloitte USI' && phone.length > 5;
    document.body.innerHTML = ok ? '<h1>Thank you for applying!</h1>' : '<h1>Form incomplete</h1>';
  });
</script></body></html>"""


def test_modern_ats_form_is_filled_and_submitted(prof, answers, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    from src.config import Education, Role

    prof.location = "Bangalore, India"
    prof.phone = "+91-8106261011"
    prof.languages = ["English", "Hindi"]
    prof.experience = [Role(company="Deloitte USI", title="Python Backend Engineer", start="2026-01"),
                       *prof.experience]
    prof.education = [Education(degree="B.Tech, Computer Science", institution="RLJIT", year="2023")]
    page_file = tmp_path / "modern.html"
    page_file.write_text(MODERN_FORM, encoding="utf-8")

    async def run():
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            page.set_default_timeout(10_000)
            result = await BaseApplier().apply(page, page_file.as_uri(), Answerer(prof, answers, None, False),
                                               tmp_path / "r.docx", False, tmp_path / "s.png")
            await browser.close()
            return result

    result = asyncio.run(run())
    assert result.status == "submitted", result.error


def test_education_and_employer_answers(prof, answers):
    from src.config import Education

    prof.education = [Education(degree="Bachelor of Technology, Computer Science & Engineering",
                                institution="R.L. Jalappa Institute of Technology", year="2023", end_month="June")]
    a = Answerer(prof, answers, None, False)
    assert a.static("School*") == "R.L. Jalappa Institute of Technology"
    assert a.static("Discipline") == "Computer Science & Engineering"
    assert a.static("End date month*") == "June"
    assert a.static("End date year") == "2023"
    assert a.static("Most Recent Employer*") == prof.current_role.company
    degree = asyncio.run(a.answer("Degree*", "single choice", ["High School", "Bachelor's Degree", "Master's Degree"]))
    assert degree == "Bachelor's Degree"
    assert asyncio.run(a.answer("Country*", "single choice", ["Germany", "India"])) == "India"
    assert a.static("Are you subject to any employment agreements and/or post-employment restrictions?") == "No"


def test_year_fields_get_only_the_year(prof, answers):
    from src.config import Education

    prof.education = [Education(degree="B.Tech, CS", institution="X", year="May 2023", start_year="2019-06")]
    a = Answerer(prof, answers, None, False)
    assert a.static("Start date year*") == "2019"
    assert a.static("End date year") == "2023"


COMBO_WITH_OLD_TEXT = r"""<html><body><form>
<label for="sk">Primary skill*</label>
<input id="sk" role="combobox" aria-required="true" value="React">
<div id="menu" role="listbox"></div></form>
<script>
  const all = ['Go', 'Java', 'Python', 'React', 'Rust'];
  const sk = document.getElementById('sk'), menu = document.getElementById('menu');
  const render = () => {
    menu.innerHTML = all.filter(o => o.toLowerCase().includes(sk.value.toLowerCase()))
      .map(o => `<div role="option" style="display:none">${o}</div>`).join('');  // options hidden until filtered
    if (sk.value) menu.querySelectorAll('[role=option]').forEach(o => o.style.display = 'block');
  };
  sk.addEventListener('input', render);
</script></body></html>"""


def test_combobox_search_text_is_cleared_before_typing(prof, answers, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    from src.applying.form_filler import _fill_combobox

    page_file = tmp_path / "combo.html"
    page_file.write_text(COMBO_WITH_OLD_TEXT, encoding="utf-8")
    typed = {}

    class PythonAnswerer:
        async def answer(self, question, kind, options, required=False):
            return "Python"

    async def run():
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            await page.goto(page_file.as_uri())
            await _fill_combobox(page, page.locator("#sk"), "Primary skill", PythonAnswerer(), True)
            typed["value"] = await page.locator("#sk").input_value()
            await browser.close()

    asyncio.run(run())
    assert typed["value"] == "Python"  # not "ReactPython"
