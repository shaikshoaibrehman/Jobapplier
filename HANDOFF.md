# Job Applier Agent – handoff for testing

Python 3.11+ agent that searches jobs outside India, filters for visa sponsorship and fit, tailors resumes with AI,
auto-applies where possible, hands the rest to the user on Telegram, and optionally cold-emails HR/agencies.
Repo layout, conventions and commands: `AGENTS.md`. User guide: `README.md`. Unit tests: `pytest -q` (203 pass,
no network needed; browser tests need `playwright install chromium`).

## Run modes (`python main.py --mode ...`)
| Mode | What it does |
|---|---|
| `all` | 24/7: Telegram bot + scheduler (search 60 min, apply 5 min, cold email 20 min, digest 08:00 IST, cleanup daily) |
| `search [--dry-run]` | one search cycle (dry-run: nothing saved) |
| `apply [--dry-run] [--job ID]` | one apply cycle (dry-run: fills forms, no submit/send) |
| `outreach [--dry-run]` | one cold-email cycle (dry-run: shows found emails + drafts) |
| `test-llm` | checks every configured AI provider/model with the keys in `.env` |
| `test-email` / `test-outreach` | sends one email to yourself (prints a diagnosis if Gmail is blocked) |
| `test-tailor --jd-file F` | tailors the resume to a job description file |
| `resume-check` | resume quality report + AI rewrite suggestions |
| `refresh-sponsors` | downloads UK/NL official sponsor registers |

## Pipeline
1. **Search** (`src/sources`): jobspy guest search (LinkedIn, Indeed, Glassdoor, Google, Bayt, Seek, HelloWork,
   ZipRecruiter, sequential with delays, 429 → site paused 3 h), public ATS boards (Greenhouse, Lever, Ashby,
   SmartRecruiters, Workable; `config/companies.yaml` + auto-discovered), Arbeitnow/Remotive/RemoteOK.
2. **Filter** (`src/filtering`): India/remote exclusion, visa score (keywords + UK/NL sponsor registers + Gulf rule),
   relevance (title + skills; Python/AI terms always pass), role-level duplicates (same company+title never twice),
   **AI screening** (`ai_screen.py`: language required, years, visa, fit, blockers) on jobs that passed the rules.
3. **Apply** (`src/applying/orchestrator.py`), one job per company per batch, ATS jobs first:
   resolve apply method → for job-site jobs look up the same job on the company portal (`direct_lookup.py`) →
   tailor resume (`src/tailoring`) → ATS form via Playwright (`form_filler.py`, `ats_appliers.py`) | email | manual
   handoff on Telegram. Failed forms send unanswered questions to Telegram; replies are remembered
   (`LearnedAnswer`) and the job is retried.
4. **Outreach** (`src/outreach`, off by default, `/coldemail on`): agencies from `config/agencies.yaml` + company
   sites → recruiting emails published on their own domain → default resume + note, 15/day, follow-up after 7 days,
   IMAP bounce/reply/opt-out handling.
5. **Telegram** (`src/telegram_bot`): notifications (IST), buttons (applied / not interested / referral), commands:
   /status /jobs /applied /emails /pending /approve /reject /cv /referral /resumecheck /answers /forget /search
   /apply /outreach /optout /coldemail on|off /applyemail on|off /pause /resume /digest /stats /settings /help.

## AI provider switch (`.env`)
- Laptop: `LLM_PROVIDERS=ollama` (local, `OLLAMA_MODEL=qwen2.5:7b-instruct`). AI screening off by default (slow).
- Server: `LLM_PROVIDERS=gemini,groq` with `GEMINI_API_KEY` / `GROQ_API_KEY`. Order of fallback:
  Gemini models (`GEMINI_MODELS`) → Groq models → no AI (base resume / templates). 429/5xx → next model.
  Screening uses `GEMINI_SCREEN_MODELS` (Gemma first, largest free daily limit). Code: `src/llm/providers.py`.
- **Model IDs are defaults and unverified** (`gemini-3.5-flash-lite`, `gemma-4-31b-it`, …): run `--mode test-llm`
  and adjust `GEMINI_MODELS` to the IDs AI Studio lists for the key.

## Server (Ubuntu 22.04/24.04, works on 1 GB RAM)
```
git clone git@github.com:shaikshoaibrehman/Jobapplier.git ~/src/Jobapplier   # on the server (deploy key)
bash ~/src/Jobapplier/deploy/server_setup.sh                                  # first time: reset + install
bash ~/src/Jobapplier/deploy/update.sh                                        # later: git pull + restart
```
`deploy/update.sh` = `git pull --ff-only` + `server_setup.sh --update` (no reset, no questions).
`deploy/server_setup.sh` (asks to type RESET; `--yes` skips questions, `--fresh` also wipes job history):
backs up and removes user/root crontabs, custom /etc/cron.d files, non-package systemd units (keeps
snap/cloud/oracle/ssh/system units), Docker containers, tmux/screen, leftover python/node/java processes, old
~/jobapplier; then installs packages, Python 3.11+ (deadsnakes on 22.04), 4 GB swap, IST timezone, app in
~/jobapplier, venv + requirements, Chromium + deps, `.env` via wizard (sets `LLM_PROVIDERS=gemini,groq`), and the
`jobapplier` systemd service (boot start, restart on crash). Re-run to update. Data: `~/.jobapplier/jobs.db`.

## Added in the "less user work, more applications" round (commits 6344054..e6793b4)
| Feature | Where | Config / command |
|---|---|---|
| Form questions never wait on Telegram; best guesses fill required fields | `orchestrator._manual`, `question_answerer.guess_answer` | `apply.ask_questions_on_telegram: false`, `apply.guess_unanswered: true` |
| Greenhouse emailed security codes read from Gmail | `ats_appliers` + `mailbox.find_security_code` | automatic |
| Apply order: ATS → posted <48 h → relevance; Google dropped | `orchestrator.run_cycle` | `jobspy_sites` |
| Naukrigulf, GulfTalent, Wellfound (HTML, 3 h block cooldown) | `src/sources/scraped.py` | `/naukrigulf on\|off`, `/source <name> on\|off` |
| MyCareersFuture, Bundesagentur, EURES (official APIs) | `src/sources/gov_boards.py` | `search.boards` |
| Personio ATS (detect, XML feed, applier) | `ats.py`, `ats_boards.personio`, `PersonioApplier` | `apply.ats_enabled` |
| Recruiter/referral email after strong applies (published contacts only) | `Outreach.referral_for_job`, `agent.send_referrals` | `outreach.referrals`, `/coldemail on` |
| HR auto-replies (acknowledgement / info / rejection); interview, salary → Telegram | `src/outreach/responder.py`, `campaign._respond` | automatic, max 2 per thread |
| Cover letter per job (forms + email body) | `ResumeTailor.cover_letter` | `tailoring.cover_letter` |
| Follow-up 7–14 days after emailed applications | `orchestrator.follow_up_applications` | `apply.follow_up_enabled` |
| Remote +0.08 relevance; per-country apply windows | `evaluate.py`, `orchestrator.in_apply_window` | `filters.remote_boost`, `apply.apply_windows` |
| Conversion report | `src/conversion.py` | `/conversion [days]`, `/interview <id>` |
| Personal details for forms (salary per country, nationality, passport, postcode, gender) | `config/profile.yaml`, `answers.yaml`, `Profile.salary_for` | edit profile |
| **Workday** auto-apply: one account per full host (`AtsAccount`), Gmail verification link, multi-step form; 2 failures in 7 days → manual | `src/applying/workday.py`, `mailbox.find_verification_link` | `apply.ats_enabled` (workday) |
| Interview requests → Telegram with one-tap Calendly/Teams/Zoom/Meet buttons | `responder.meeting_links`, `campaign._respond` | automatic |
| More "no sponsorship" phrases (EU passport, existing work permit…) | `config/visa_patterns.yaml` | edit file |
| Sponsor-register companies → their job boards (~40 probed/cycle) | `src/sources/sponsor_targets.py` | `search.sponsor_probe_per_cycle` |
| Hacker News "Who is hiring?" posts offering visas (daily) | `src/sources/hn_hiring.py` | board `hn_hiring` |
| Remote-from-India boards: Himalayas, We Work Remotely, Working Nomads | `src/sources/remote_boards.py` | boards; skip visa filter (no visa needed) |
| Agencies in UK/DE/NL/IE/SG (email names their market) | `config/agencies.yaml`, `composer.agency_template` | `/coldemail on` |
| Extra job titles approved in Telegram | `src/titles.py` | `/titles` |
| Poland, Portugal, Estonia, Czechia, Lithuania, Malta, Cyprus | `config.yaml`, `location.py`, `visa_patterns.yaml` | `search.locations` |
| Open-application / talent-pool postings, once per company | `relevance.is_open_application` | automatic |
| Job-alert emails from Gmail (every 2 h) | `src/sources/alert_emails.py` | board `job_alerts` (you create the alerts) |
| Funding-news startups → job boards (daily) | `src/sources/funding_news.py` | `search.funding_news` |
| Cold emails at 09:00–11:30 recipient time | `Outreach.in_send_window` | `outreach.send_window` |
| Warm companies first (replied/interviewed) | `src/warm.py` | automatic |
| Re-apply to roles re-posted 60+ days later (not rejected) | `orchestrator.reapply_due` | automatic |
| Weekly learning: boost best-converting sources/countries | `src/learning.py` | automatic (needs 30+ applications per group) |

Unverified on live sites: Workday tenants (log: "Workday account created", step errors + screenshots), Naukrigulf/GulfTalent/Wellfound selectors (log line "<site>: N cards parsed"),
EURES/Bundesagentur endpoints ("unavailable" warnings), Personio form layout, Greenhouse code email format.

## Test checklist (real network – not possible from the developer machine)
1. `pytest -q` → 203 passed.
2. `--mode test-llm` with real Gemini/Groq keys → each model OK, or note failing model IDs.
3. `--mode test-email` → email received (fails with a diagnosis on networks blocking SMTP).
4. `--mode search --dry-run` → per-source results; jobspy 429s pause LinkedIn; note sources that return 0.
5. `--mode apply --dry-run` on queued jobs → screenshots in `logs/screenshots/`; check Greenhouse (react-select
   dropdowns), Lever (location autocomplete, language grid), Ashby (CAPTCHA false positive fixed?), SmartRecruiters
   (shadow DOM). Report the "Apply cycle:" lines from `logs/agent.log`.
6. Telegram: /start /status; a failed form sends ❓ questions → reply → "Retrying"; 👥 referral button.
7. `--mode outreach --dry-run` (with /coldemail on) → agency/company emails found + drafts.
8. Server: run `deploy/server_setup.sh` on a fresh Ubuntu VM → service active, `journalctl -u jobapplier -f`.

## Known limits / unverified on real sites
- Auto-apply on real ATS forms not yet observed end-to-end (all fixes from live logs are covered by local HTML tests).
- Ashby CAPTCHA and SmartRecruiters "submit not found" causes are inferred from logs.
- LinkedIn/Indeed rate-limit cloud IPs more; Google Jobs often returns no data.
- Gmail SMTP is blocked on corporate networks; run on a personal machine or server.
- `experience_round_up: 1` states N years when the user has N-1 (user's choice; visa-letter risk documented).
