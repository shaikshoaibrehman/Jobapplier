# AGENTS.md

- Python 3.12 venv in `.venv` (`py -3.12 -m venv .venv`; Python 3.14 lacks wheels for some deps).
- Install: `.venv\Scripts\python -m pip install -r requirements.txt` then `.venv\Scripts\python -m playwright install chromium`.
- Tests: `.venv\Scripts\python -m pytest -q` (no network needed; browser test uses a local HTML form).
- Smoke: `.venv\Scripts\python main.py --mode search --dry-run`.
- Layout: `src/sources` (job sources), `src/filtering` (location/visa/relevance), `src/tailoring` (LLM resume + DOCX),
  `src/applying` (resolver, Playwright form engine, email, orchestrator), `src/telegram_bot`, `src/agent.py` (wiring),
  `main.py` (CLI + scheduler). DB is SQLite via peewee at `~/.jobapplier/jobs.db` (outside the code folder and
  OneDrive; override with `JOBAPPLIER_DATA_DIR`). An old `<code>/data/jobs.db` is copied there once on start.
- Config: `config/*.yaml`, secrets in `.env` (never commit). Profile YAML is the single source of truth for resumes.
- `src/outreach` = cold emails to HR (domains -> finder -> composer -> campaign; mailbox = IMAP bounces/replies),
  referral emails after strong applies (`Outreach.referral_for_job`), and `responder.py` (auto-replies to HR on safe
  topics only; interview/salary/offer go to Telegram). Never guess email addresses; one contact per company domain;
  opt-out line in cold emails.
- Job sources: jobspy sites, ATS boards (`src/sources/ats_boards.py`, incl. Personio; Workday applier in `src/applying/workday.py`), `boards.py` APIs,
  `scraped.py` (Naukrigulf, GulfTalent, Wellfound; 3 h cooldown when blocked), `gov_boards.py` (MyCareersFuture,
  Bundesagentur, EURES). New sources must fail soft (log + return []).
- LLM: `LLM_PROVIDERS` in `.env` = `ollama` (laptop) or `gemini,groq` (server), see `src/llm/providers.py`;
  every LLM call must have a non-LLM fallback.
- Server: Ubuntu 24.04 Oracle VM, `deploy/server_setup.sh` (first install), `deploy/update.sh` (git pull + restart).
- The user develops on an Elevance corporate laptop but runs the agent on a server / personal laptop. The corporate
  network may block some downloads/APIs.
