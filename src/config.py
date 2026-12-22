from __future__ import annotations

import datetime as dt
import functools
import logging
import os
import shutil
import sqlite3
from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
# The agent's memory (which jobs were seen / applied / sent) lives OUTSIDE the code folder, so unzipping an
# update into a new folder never wipes it, and outside OneDrive, whose syncing can corrupt SQLite files.
# Override with the JOBAPPLIER_DATA_DIR environment variable.
DATA_DIR = Path(os.environ.get("JOBAPPLIER_DATA_DIR") or Path.home() / ".jobapplier")
LEGACY_DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "jobs.db"
SPONSOR_DIR = DATA_DIR / "sponsors"
BROWSER_DIR = DATA_DIR / "browser"
RESUME_DIR = ROOT / "resumes" / "tailored"
LOG_DIR = ROOT / "logs"
SCREENSHOT_DIR = LOG_DIR / "screenshots"


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_smtp_port: int = 587
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b-instruct"
    # Which AI to use, in fallback order: "ollama" (local), or hosted "gemini,groq" for small servers.
    llm_providers: str = "ollama"
    gemini_api_key: str = ""
    gemini_models: str = "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemma-4-31b-it"
    gemini_screen_models: str = "gemma-4-31b-it,gemini-3.1-flash-lite,gemini-3.5-flash-lite"
    groq_api_key: str = ""
    groq_models: str = "openai/gpt-oss-120b,qwen/qwen3.8-27b"
    groq_screen_models: str = "openai/gpt-oss-20b,qwen/qwen3.8-27b"


class SearchCfg(BaseModel):
    keywords: list[str] = []
    locations: list[str] = []
    jobspy_sites: list[str] = ["linkedin", "indeed", "glassdoor", "google"]
    site_locations: dict[str, list[str]] = {}
    jobspy_delay_seconds: float = 20
    blocked_cooldown_minutes: int = 180
    linkedin_fetch_description: bool = True
    results_per_query: int = 25
    hours_old: int = 72
    queries_per_cycle: int = 6
    exclude_countries: list[str] = ["IN"]
    exclude_phrases: list[str] = []
    include_remote_worldwide: bool = False
    boards: list[str] = ["arbeitnow", "remotive", "remoteok"]
    ats_polling: bool = True
    ats_companies_per_cycle: int = 40
    title_min_score: float = 0.5
    ats_discovery_per_cycle: int = 15
    sponsor_probe_per_cycle: int = 40  # official sponsor-register companies checked for a job board
    funding_news: bool = True  # startups in "X raises Y" news: look for their job boards once a day


class FilterCfg(BaseModel):
    require_visa: bool = True
    visa_min_confidence: float = 0.4
    min_relevance: float = 0.35
    must_apply_terms: list[str] = ["Python", "AI", "ML", "machine learning", "artificial intelligence", "LLM",
                                   "GenAI", "generative AI", "deep learning", "NLP"]
    must_apply_requires_tech_title: bool = True
    remote_boost: float = 0.08  # remote jobs rank a bit higher
    ai_screening: bool | str = "auto"  # true | false | "auto" (on with Gemini/Groq, off with local Ollama)
    ai_screening_max_per_cycle: int = 80


class ApplyCfg(BaseModel):
    enabled: bool = True
    ats_enabled: list[str] = ["greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio", "workday"]
    email_enabled: bool = True
    min_relevance_to_auto_apply: float = 0.5
    max_per_day: int = 40
    max_per_company_30d: int = 2
    max_jobs_per_company_30d: int = 3
    skip_form_after_failures: int = 2
    direct_lookup: bool = True
    guess_unanswered: bool = True  # required questions nothing could answer get a best guess instead of manual
    # Per-country local-time windows for auto-apply submissions, e.g. {"DE": "08:00-11:00", "default": ""}.
    apply_windows: dict[str, str] = {}
    follow_up_enabled: bool = True  # one follow-up 7-14 days after an emailed application with no reply
    ask_questions_on_telegram: bool = False  # send unanswered form questions to Telegram (nothing waits for them)
    direct_lookup_web_search: bool = True
    direct_lookup_web_per_cycle: int = 25
    email_max_per_day: int = 20
    email_max_per_domain_per_day: int = 3
    batch_size: int = 5
    headless: bool = True
    slow_mo_ms: int = 0
    llm_free_text_answers: bool = True


class TailorCfg(BaseModel):
    experience_round_up: int = 1
    generate_pdf: bool = True
    max_skills: int = 20
    cover_letter: bool = True  # AI cover letter per job (forms' cover-letter fields, email body)


class SchedulerCfg(BaseModel):
    search_interval_minutes: int = 60
    apply_interval_minutes: int = 30
    digest_time: str = "08:00"
    timezone: str = "Asia/Kolkata"
    health_no_jobs_hours: int = 6


class LlmCfg(BaseModel):
    timeout_seconds: int = 240
    temperature: float = 0.3
    num_ctx: int = 4096
    num_predict: int = 1200
    keep_alive: str = "30m"


class SponsorCfg(BaseModel):
    enabled: bool = True
    refresh_days: int = 7


class OutreachCfg(BaseModel):
    enabled: bool = True
    max_per_day: int = 15
    min_gap_minutes: int = 20
    followup_days: int = 7
    use_llm: bool = True
    web_search: bool = True
    domains_per_cycle: int = 10
    named_contacts: bool = True
    send_window: str = "09:00-11:30"  # local time in the recipient's country; "" = any time
    referrals: bool = True  # after applying to a strong match, email that company's published recruiting contact
    referral_min_relevance: float = 0.6
    exclude_countries: list[str] = ["IN"]
    interval_minutes: int = 20


class HousekeepingCfg(BaseModel):
    keep_resumes_days: int = 7  # jobs that are finished (applied, emailed, you applied, rejected, filtered)
    keep_pending_resumes_days: int = 30  # jobs still waiting for you to apply manually
    keep_screenshots_days: int = 14


class AppConfig(BaseModel):
    search: SearchCfg = SearchCfg()
    filters: FilterCfg = FilterCfg()
    apply: ApplyCfg = ApplyCfg()
    tailoring: TailorCfg = TailorCfg()
    scheduler: SchedulerCfg = SchedulerCfg()
    llm: LlmCfg = LlmCfg()
    sponsor_registers: SponsorCfg = SponsorCfg()
    outreach: OutreachCfg = OutreachCfg()
    housekeeping: HousekeepingCfg = HousekeepingCfg()


class Role(BaseModel):
    company: str
    title: str
    location: str = ""
    start: str
    end: str = "present"
    bullets: list[str] = []


class Education(BaseModel):
    degree: str
    institution: str
    year: str = ""
    location: str = ""
    field: str = ""  # e.g. "Computer Science" (forms ask "Discipline" / "Field of study")
    start_year: str = ""
    end_month: str = ""  # e.g. "June" (forms ask "End date month")

    def model_post_init(self, _ctx) -> None:
        if not self.field and "," in self.degree:  # "Bachelor of Technology, Computer Science & Engineering"
            self.field = self.degree.split(",", 1)[1].strip()


class Project(BaseModel):
    name: str
    description: str = ""
    tech: list[str] = []


class Profile(BaseModel):
    name: str
    email: str
    phone: str = ""
    location: str = ""
    linkedin: str = ""
    github: str = ""
    website: str = ""
    headline: str = ""
    summary: str = ""
    total_experience_years: float | None = None
    visa_note: str = ""
    notice_period: str = "30 days"
    expected_salary: str = "Negotiable"
    expected_salary_by_country: dict[str, str] = {}
    nationality: str = ""
    has_valid_passport: bool | None = None
    postal_code: str = ""
    gender: str = ""

    def salary_for(self, country_code: str | None) -> str:
        return self.expected_salary_by_country.get((country_code or "").upper()) or self.expected_salary
    target_titles: list[str] = []
    skills: list[str] = []
    experience: list[Role] = []
    education: list[Education] = []
    certifications: list[str] = []
    projects: list[Project] = []
    languages: list[str] = []

    @property
    def first_name(self) -> str:
        return self.name.split()[0] if self.name else ""

    @property
    def last_name(self) -> str:
        parts = self.name.split()
        return " ".join(parts[1:]) if len(parts) > 1 else ""

    @property
    def current_role(self) -> Role | None:
        return self.experience[0] if self.experience else None

    @property
    def whole_years(self) -> int:
        """Years as stated on the resume: rounded to nearest (2.9 -> 3), never cut down."""
        return int(self.years + 0.5)

    @property
    def years(self) -> float:
        if self.total_experience_years is not None:
            return float(self.total_experience_years)
        starts = [parse_ym(r.start) for r in self.experience if parse_ym(r.start)]
        if not starts:
            return 0.0
        return round((dt.date.today() - min(starts)).days / 365.25, 1)


def parse_ym(value: str) -> dt.date | None:
    try:
        y, m = str(value).strip().split("-")[:2]
        return dt.date(int(y), int(m), 1)
    except (ValueError, AttributeError):
        return None


class AnswerRule(BaseModel):
    patterns: list[str]
    answer: str


class Answers(BaseModel):
    rules: list[AnswerRule] = Field(default_factory=list)


def load_yaml(name: str) -> dict:
    path = CONFIG_DIR / name
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@functools.cache
def secrets() -> Secrets:
    return Secrets()


@functools.cache
def config() -> AppConfig:
    return AppConfig.model_validate(load_yaml("config.yaml"))


@functools.cache
def profile() -> Profile:
    return Profile.model_validate(load_yaml("profile.yaml"))


@functools.cache
def answers() -> Answers:
    return Answers.model_validate(load_yaml("answers.yaml"))


@functools.cache
def visa_patterns() -> dict:
    return load_yaml("visa_patterns.yaml")


@functools.cache
def agencies() -> list[dict]:
    return [a for a in (load_yaml("agencies.yaml").get("agencies") or []) if isinstance(a, dict) and a.get("domain")]


@functools.cache
def companies() -> dict[str, list[str]]:
    return {k: list(v or []) for k, v in load_yaml("companies.yaml").items()}


def ensure_dirs() -> None:
    for d in (DATA_DIR, SPONSOR_DIR, BROWSER_DIR, RESUME_DIR, LOG_DIR, SCREENSHOT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    migrate_legacy_data()


def migrate_legacy_data(legacy: Path = LEGACY_DATA_DIR, target: Path = DATA_DIR) -> bool:
    """One-time copy of an old <code folder>/data/jobs.db to the new location (keeps all job history)."""
    old_db, new_db = legacy / "jobs.db", target / "jobs.db"
    if new_db.exists() or not old_db.exists() or old_db.resolve() == new_db.resolve():
        return False
    target.mkdir(parents=True, exist_ok=True)
    src, dst = sqlite3.connect(old_db), sqlite3.connect(new_db)
    try:
        src.backup(dst)  # consistent copy, including anything still in the WAL file
    finally:
        src.close()
        dst.close()
    if (legacy / "sponsors").exists() and not any((target / "sponsors").glob("*.txt")):
        shutil.copytree(legacy / "sponsors", target / "sponsors", dirs_exist_ok=True)
    logging.getLogger(__name__).info("Moved job history from %s to %s", old_db, new_db)
    return True
