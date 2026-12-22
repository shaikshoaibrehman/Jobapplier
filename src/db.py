from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

from peewee import (
    BooleanField,
    CharField,
    DateTimeField,
    FloatField,
    ForeignKeyField,
    IntegerField,
    Model,
    SqliteDatabase,
    TextField,
    fn,
)

db = SqliteDatabase(None)
log = logging.getLogger(__name__)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class Base(Model):
    class Meta:
        database = db


class Job(Base):
    source = CharField()
    external_id = CharField(null=True)
    fingerprint = CharField(unique=True)
    role_key = CharField(null=True, index=True)
    company_domain = CharField(null=True)
    url = TextField(index=True)
    apply_url = TextField(null=True)
    final_url = TextField(null=True)
    ats_type = CharField(null=True)
    ats_token = CharField(null=True)
    ats_job_id = CharField(null=True)
    apply_email = CharField(null=True)
    title = CharField()
    company = CharField()
    location_raw = CharField(default="")
    country_code = CharField(null=True)
    remote = BooleanField(default=False)
    description = TextField(default="")
    posted_at = DateTimeField(null=True)
    follow_up_sent = BooleanField(default=False)
    found_at = DateTimeField(default=utcnow, index=True)
    visa_status = CharField(default="unknown")
    visa_confidence = FloatField(default=0.0)
    visa_evidence = TextField(default="[]")
    visa_type = CharField(null=True)
    known_sponsor = BooleanField(default=False)
    relevance = FloatField(default=0.0)
    required_years = IntegerField(null=True)
    # filtered | queued | applying | applied | email_sent | manual_pending | manual_done | failed | ignored
    status = CharField(default="queued", index=True)
    status_reason = TextField(null=True)
    closed_at = DateTimeField(null=True)
    updated_at = DateTimeField(default=utcnow)

    @property
    def evidence(self) -> list[str]:
        return json.loads(self.visa_evidence or "[]")

    def set_status(self, status: str, reason: str | None = None) -> None:
        self.status, self.status_reason, self.updated_at = status, reason, utcnow()
        self.save()


class ResumeVersion(Base):
    job = ForeignKeyField(Job, backref="resumes", on_delete="CASCADE")
    docx_path = TextField()
    pdf_path = TextField(null=True)
    keywords_added = TextField(default="[]")
    changes = TextField(default="[]")
    experience_adjustment = TextField(default="{}")
    model = CharField(default="")
    cover_letter = TextField(null=True)
    created_at = DateTimeField(default=utcnow)

    @property
    def best_path(self) -> str:
        return self.pdf_path or self.docx_path


class Application(Base):
    job = ForeignKeyField(Job, backref="applications", on_delete="CASCADE")
    resume = ForeignKeyField(ResumeVersion, null=True)
    method = CharField()  # ats | email | manual
    status = CharField()  # submitted | failed | manual_pending | manual_done | dry_run
    company = CharField(default="")
    to_email = CharField(null=True)
    subject = TextField(null=True)
    body = TextField(null=True)
    confirmation = TextField(null=True)
    error = TextField(null=True)
    got_interview = BooleanField(default=False)  # set when the company proposes an interview
    screenshot_path = TextField(null=True)
    created_at = DateTimeField(default=utcnow, index=True)


class SearchRun(Base):
    source = CharField()
    query = CharField(default="")
    found = IntegerField(default=0)
    error = TextField(null=True)
    duration_secs = FloatField(default=0.0)
    ran_at = DateTimeField(default=utcnow, index=True)


class AtsCompany(Base):
    ats = CharField()
    token = CharField()
    origin = CharField(default="seed")  # seed | discovered
    active = BooleanField(default=True)
    failures = IntegerField(default=0)
    last_polled = DateTimeField(null=True)

    class Meta:
        indexes = ((("ats", "token"), True),)


class Setting(Base):
    key = CharField(unique=True)
    value = TextField(default="")


class OutreachDomain(Base):
    """A company website scanned for HR/recruiting emails."""
    domain = CharField(unique=True)
    company = CharField(default="")
    company_key = CharField(default="", index=True)
    country = CharField(null=True)
    about = TextField(default="")  # page title / meta description, used to personalise the email
    roles = TextField(default="[]")  # job titles seen from this company
    scanned_at = DateTimeField(null=True)
    found = IntegerField(default=0)
    blocked = BooleanField(default=False)  # /optout or company replied "no"
    agency = BooleanField(default=False)  # recruitment agency (different email text)
    error = TextField(null=True)


class OutreachContact(Base):
    email = CharField(unique=True)
    domain = CharField(index=True)
    company = CharField(default="")
    country = CharField(null=True)
    kind = CharField(default="role")  # role | named | job_post | general
    source_url = TextField(default="")
    # new | sent | followed_up | replied | bounced | opted_out | skipped
    status = CharField(default="new", index=True)
    subject = TextField(null=True)
    body = TextField(null=True)
    message_id = CharField(null=True)
    sent_at = DateTimeField(null=True)
    followup_at = DateTimeField(null=True)
    error = TextField(null=True)
    auto_reply_count = IntegerField(default=0)  # automatic answers to their replies (max 2)
    found_at = DateTimeField(default=utcnow)


class LearnedAnswer(Base):
    """Answers you gave in Telegram to form questions; reused automatically on every future form."""
    question = CharField(unique=True)  # normalised question text
    label = TextField(default="")  # question as it appeared
    answer = TextField()
    created_at = DateTimeField(default=utcnow)


class AskedQuestion(Base):
    """A form question sent to you on Telegram, waiting for your reply."""
    message_id = IntegerField(unique=True)
    job_id = IntegerField(index=True)
    question = TextField()
    answered = BooleanField(default=False)
    created_at = DateTimeField(default=utcnow)


class AtsAccount(Base):
    """Candidate accounts the agent created on ATS sites that require one (Workday), one per full host."""
    host = CharField(unique=True)  # e.g. company.wd3.myworkdayjobs.com
    email = CharField()
    password = CharField()
    verified = BooleanField(default=False)
    created_at = DateTimeField(default=utcnow)


MODELS = [Job, ResumeVersion, Application, SearchRun, AtsCompany, Setting, OutreachDomain, OutreachContact,
          LearnedAnswer, AskedQuestion, AtsAccount]


def init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db.init(str(path), pragmas={"journal_mode": "wal", "foreign_keys": 1, "busy_timeout": 10000})
    db.connect(reuse_if_open=True)
    added = _add_missing_columns()  # before create_tables, which would try to index the missing column
    db.create_tables(MODELS)
    if "role_key" in added:
        from src.filtering.relevance import role_key

        for job in Job.select(Job.id, Job.company, Job.title):
            Job.update(role_key=role_key(job.company, job.title)).where(Job.id == job.id).execute()


def _add_missing_columns() -> set[str]:
    """Databases created by an older version lack newer columns; create_tables never alters existing tables."""
    from playhouse.migrate import SqliteMigrator, migrate

    tables = set(db.get_tables())
    migrator = SqliteMigrator(db)
    added: set[str] = set()
    # Any column in a model but not in an existing table is added (nullable), so a database from any older
    # version keeps working without manual steps.
    for model in MODELS:
        table = model._meta.table_name
        if table not in tables:
            continue
        existing = {c.name for c in db.get_columns(table)}
        missing = [f for f in model._meta.sorted_fields if f.column_name not in existing and f.name != "id"]
        for f in missing:
            column = nullable_column(f)
            if column is None:
                log.warning("Database upgrade: can't auto-add %s.%s (%s); add it manually",
                            table, f.column_name, type(f).__name__)
                continue
            migrate(migrator.add_column(table, f.column_name, column))
            log.info("Database upgraded: added %s.%s", table, f.column_name)
            if table == "job":
                added.add(f.column_name)
    return added


def nullable_column(field):
    """A nullable column of the same storage type, for ALTER TABLE ADD COLUMN.
    Foreign keys become plain integers: that is how SQLite stores them, and it can't add the constraint later."""
    if isinstance(field, ForeignKeyField):
        return IntegerField(null=True)
    try:
        return field.__class__(null=True)
    except TypeError:  # field types with required constructor arguments
        return None


def get_setting(key: str, default: str = "") -> str:
    row = Setting.get_or_none(Setting.key == key)
    return row.value if row else default


def set_setting(key: str, value) -> None:
    Setting.insert(key=key, value=str(value)).on_conflict(
        conflict_target=[Setting.key], update={Setting.value: str(value)}
    ).execute()


def is_paused() -> bool:
    return get_setting("paused", "0") == "1"


SWITCH_DEFAULTS = {"coldemail": False, "applyemail": True, "naukrigulf": True, "gulftalent": True, "wellfound": True}  # cold emails stay off until /coldemail on


def switch_on(name: str) -> bool:
    """Telegram on/off switches (coldemail, applyemail). Survive restarts."""
    return get_setting(f"switch:{name}", "1" if SWITCH_DEFAULTS.get(name, True) else "0") == "1"


def set_switch(name: str, on: bool) -> None:
    set_setting(f"switch:{name}", "1" if on else "0")


def day_start() -> dt.datetime:
    return utcnow().replace(hour=0, minute=0, second=0, microsecond=0)


def count_applications_since(since: dt.datetime, method: str | None = None, company: str | None = None) -> int:
    q = Application.select().where(
        Application.created_at >= since, Application.status == "submitted"
    )
    if method:
        q = q.where(Application.method == method)
    if company:
        q = q.where(fn.LOWER(Application.company) == company.lower())
    return q.count()


def status_counts(since: dt.datetime | None = None) -> dict[str, int]:
    q = Job.select(Job.status, fn.COUNT(Job.id).alias("n")).group_by(Job.status)
    if since:
        q = q.where(Job.found_at >= since)
    return {r.status: r.n for r in q}
