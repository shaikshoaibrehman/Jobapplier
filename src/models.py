from __future__ import annotations

import datetime as dt

from pydantic import BaseModel


class JobListing(BaseModel):
    source: str
    external_id: str | None = None
    url: str
    apply_url: str | None = None
    title: str
    company: str
    location: str = ""
    country_code: str | None = None
    remote: bool = False
    description: str = ""
    posted_at: dt.datetime | None = None
    ats_type: str | None = None
    ats_token: str | None = None
    ats_job_id: str | None = None
    emails: list[str] = []
    company_domain: str | None = None
