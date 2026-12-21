# Job Applier Agent

A 24/7 agent that finds jobs abroad offering visa sponsorship, tailors your resume to each job with a local LLM
(Ollama), applies through supported ATS forms or by email, sends you the rest with a ready-made resume, and
reports everything on Telegram.

## How it works

```
every 60 min  search  ─► LinkedIn / Indeed / Glassdoor / Google Jobs (public guest listings, via python-jobspy)
                       ─► Greenhouse / Lever / Ashby / SmartRecruiters / Workable public job-board APIs
                       ─► Arbeitnow / Remotive / RemoteOK
              filter  ─► drop India-based jobs, excluded phrases, "no sponsorship" jobs
                       ─► visa score: JD keywords + official UK/NL sponsor registers + Gulf employer-visa rule
                       ─► match score: title vs your targets + skill overlap (+ experience gap penalty)
              notify  ─► Telegram summary of new queued jobs
every 30 min  apply   ─► resolve how to apply (follows redirects to find the real ATS / apply-by-email address)
                       ─► tailor resume with Ollama (guardrails: no invented employers/dates/skills/numbers)
                       ─► ATS form (Playwright) │ Gmail email with resume │ manual hand-off on Telegram
daily 08:00   digest  ─► funnel stats, countries, closed postings
```

Manual hand-off happens for LinkedIn/Indeed/Glassdoor listings, Workday/Taleo/iCIMS/SuccessFactors,
CAPTCHAs, email-verification codes, unanswerable required questions, or any error. You get the tailored resume,
the link, the reason and a screenshot, plus `[Done, applied]` / `[Not interested]` buttons.

## Run on a server instead (Ubuntu, 1 GB RAM is enough)

The AI runs online there (`LLM_PROVIDERS=gemini,groq` in `.env`, free API keys from aistudio.google.com and
console.groq.com); on a laptop keep `LLM_PROVIDERS=ollama`. One command resets the server (old cron jobs,
services, processes, all backed up first) and installs everything as a service that starts on boot:

```
git clone git@github.com:shaikshoaibrehman/Jobapplier.git ~/src/Jobapplier   # on the server (deploy key)
bash ~/src/Jobapplier/deploy/server_setup.sh                                  # first time: reset + install
bash ~/src/Jobapplier/deploy/update.sh                                        # later: git pull + restart
```
Then `cd ~/jobapplier && .venv/bin/python main.py --mode test-llm` to check your AI keys. See `HANDOFF.md`.

## Setup (on your personal laptop)

1. Python 3.12 and git. Then:
   ```
   py -3.12 -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. Install [Ollama](https://ollama.com), then `ollama pull qwen2.5:7b-instruct` (16 GB RAM). Alternative: `llama3.1:8b`.
3. Telegram: talk to @BotFather → `/newbot` → copy token. Send your bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
4. Gmail: create a dedicated job-search account, enable 2-Step Verification, create an App Password.
5. `python setup_wizard.py` – writes `.env`, creates the DB, installs Chromium, checks Ollama and Telegram.
6. Fill `config/profile.yaml` with your real resume data and edit `config/config.yaml` (keywords, locations).
   Review `config/answers.yaml` (form answers) and `config/companies.yaml` (ATS boards to poll).

## Run

```
python main.py --mode search --dry-run        # see what would be found; nothing saved or sent
python main.py --mode refresh-sponsors        # download UK/NL sponsor registers (also automatic weekly)
python main.py --mode test-tailor --jd-file jd.txt --title "Backend Engineer" --company Acme
python main.py --mode test-email              # one email with your base resume to yourself
python main.py --mode apply --dry-run         # fills forms, screenshots, does not submit/send
python main.py --mode all                     # 24/7 agent + Telegram bot
pytest -q                                     # unit + pipeline + browser-form tests
```

To keep it running on Windows, use Task Scheduler: action `C:\path\to\.venv\Scripts\python.exe`, arguments
`main.py --mode all`, "start in" the project folder, trigger "At log on", and "restart on failure".

## Where the agent's memory lives

The record of every job seen, applied to or sent to you is kept in `C:\Users\<you>\.jobapplier\jobs.db`. That's outside the code folder, so unzipping an update anywhere never resets it, and outside OneDrive. Jobs that were applied to or sent to you are never sent again, even after a restart. An old `data/jobs.db` from an earlier version is copied there automatically the first time. To start completely fresh, delete that file.

## Cold emails to HR (outreach)

**Off by default.** Turn it on from Telegram with `/coldemail on`, and off with `/coldemail off`. When on, it runs next to search/apply every 20 min:

1. Takes companies outside India whose jobs passed the filters.
2. Finds each company's website. It uses the job site's company link, the company's own careers link, or email domains in the post. If those fail, it searches DuckDuckGo.
3. Scans up to 8 public pages per site (home, careers, jobs, contact, about) and collects emails on the company's own domain:
   - role addresses such as careers@, hr@, jobs@, recruiting@
   - recruiters only when the company lists them as recruiting contacts
   - general inboxes as a last resort

   It never guesses addresses.
4. Sends one email per company, ever, with your default resume (built from `profile.yaml`). Ollama writes the text; a fixed template is used if Ollama fails. Every email has an opt-out line.
5. Limits: 15 per day, at least 20 minutes apart. One follow-up after 7 days, in the same thread, if there was no reply.
6. Checks the Gmail inbox with the same app password. It stops emailing addresses that bounce and companies that reply "no", and sends replies to Telegram.

```
python main.py --mode outreach --dry-run   # find HR emails + show drafts, send nothing
python main.py --mode test-outreach        # one cold email with your default resume to yourself
```

Settings: `outreach:` in `config.yaml`. Telegram: `/outreach`, `/optout <email|domain>`.

## Telegram commands

`/status /jobs /applied /emails /pending /approve <id> /reject <id> /cv <id> /search /apply /outreach
/optout <email|domain> /pause /resume /digest /stats [days] /settings /help`

## Important settings (`config/config.yaml`)

| Setting | Meaning |
|---|---|
| `filters.visa_min_confidence` | 0.4 lets "likely" sponsors through (sponsor-register or Gulf); raise to 0.6 for explicit mentions only |
| `apply.min_relevance_to_auto_apply` | below this, the job is sent to you instead of auto-applied |
| `apply.max_per_day`, `email_max_per_day`, `email_max_per_domain_per_day`, `max_per_company_30d` | safety caps (capped emails are deferred to the next day) |
| `profile.yaml: visa_note` | sentence reused in free-text work-authorisation fields and email footers |
| `.env: GMAIL_SMTP_PORT` | 587 or 465; the other port is tried automatically if blocked |
| `apply.headless` | set `false` to watch the browser fill forms |
| `tailoring.experience_round_up` | `1` states N years when you have N-1 (your choice); `0` = honest "3+ years" |

## Limits and risks

- Scrapers for LinkedIn/Indeed/Glassdoor/Google can be rate-limited or break when sites change. The agent alerts
  you after 3 consecutive failures; ATS APIs are the most reliable source.
- LinkedIn is used only as a guest for search. No login and no Easy Apply, to protect your account.
- Many ATS forms have custom questions, CAPTCHAs or email verification. Those go to manual hand-off.
- A 7B local model writes decent but not perfect text. Guardrails reject invented skills and numbers. Check a few
  resumes (`/cv <id>`) early on.
- Experience round-up: visa applications (UK CoS, H-1B, Singapore EP, Gulf attestation) check experience
  letters. A mismatch can lead to refusal.
- Coverage is broad but not "the entire internet". To widen it, add more companies to `companies.yaml`.
  The agent also auto-discovers ATS boards from links it finds.
