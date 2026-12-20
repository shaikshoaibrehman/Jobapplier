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
- `src/outreach` = cold emails to HR (domains -> finder -> composer -> campaign; mailbox = IMAP bounces/replies).
  Never guess email addresses; one email per company domain; opt-out line in every email.
- LLM is Ollama only (`src/llm/ollama_client.py`); every LLM call must have a non-LLM fallback.
- The user develops on an Elevance corporate laptop but runs the agent on a personal laptop. The corporate network
  may block some downloads/APIs.
