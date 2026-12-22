"""Detect which applicant-tracking system a URL belongs to and extract its company token / job id."""
from __future__ import annotations

import re
from typing import NamedTuple

AUTO_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio", "workday"}


class AtsRef(NamedTuple):
    ats: str
    token: str | None = None
    job_id: str | None = None


_WITH_IDS: list[tuple[str, re.Pattern]] = [
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_app\?(?:[^#]*&)?for=([\w-]+)&token=(\d+)", re.I)),
    ("greenhouse", re.compile(r"greenhouse\.io/([\w-]+)/jobs/(\d+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)/([0-9a-f-]{36})", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)/([0-9a-f-]{36})", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)/(\d+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)/j/([0-9a-z]+)", re.I)),
    ("personio", re.compile(r"([\w-]+)\.jobs\.personio\.(?:de|com)/job/(\d+)", re.I)),
    # Workday: token = full host (company.wd3.myworkdayjobs.com), job_id = path of the job posting
    ("workday", re.compile(r"((?:[\w-]+)(?:\.wd\d+)?\.myworkdayjobs\.com)/([^?#\s]*?job/[^?#\s]+)", re.I)),
]

_BOARD_ONLY: list[tuple[str, re.Pattern]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([\w-]+)/?$", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)/?$", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)/?$", re.I)),
    ("personio", re.compile(r"([\w-]+)\.jobs\.personio\.(?:de|com)/?$", re.I)),
]

_HOST_ONLY: list[tuple[str, re.Pattern]] = [
    ("greenhouse", re.compile(r"[?&]gh_jid=(\d+)", re.I)),
    ("workday", re.compile(r"myworkdayjobs\.com|myworkdaysite\.com|workday\.com/.*/job/", re.I)),
    ("taleo", re.compile(r"taleo\.net", re.I)),
    ("icims", re.compile(r"icims\.com", re.I)),
    ("successfactors", re.compile(r"successfactors\.|jobs\.sap\.com|career\d*\.sapsf", re.I)),
    ("bamboohr", re.compile(r"bamboohr\.com", re.I)),
    ("jobvite", re.compile(r"jobvite\.com", re.I)),
    ("recruitee", re.compile(r"recruitee\.com", re.I)),
    ("teamtailor", re.compile(r"teamtailor\.com", re.I)),
    ("personio", re.compile(r"jobs\.personio\.", re.I)),
    ("linkedin", re.compile(r"linkedin\.com", re.I)),
    ("indeed", re.compile(r"indeed\.", re.I)),
    ("glassdoor", re.compile(r"glassdoor\.", re.I)),
    ("google", re.compile(r"google\.com/search", re.I)),
]


def detect_ats(url: str | None) -> AtsRef | None:
    if not url:
        return None
    if url.lower().startswith("mailto:"):
        return AtsRef("email", url[7:].split("?")[0])
    for ats, pattern in _WITH_IDS:
        if m := pattern.search(url):
            return AtsRef(ats, m.group(1), m.group(2))
    for ats, pattern in _BOARD_ONLY:
        if m := pattern.search(url.split("?")[0]):
            return AtsRef(ats, m.group(1))
    for ats, pattern in _HOST_ONLY:
        if m := pattern.search(url):
            return AtsRef(ats, None, m.group(1) if ats == "greenhouse" else None)
    return None


def application_url(ats: str, token: str, job_id: str) -> str | None:
    return {
        "greenhouse": f"https://job-boards.greenhouse.io/embed/job_app?for={token}&token={job_id}",
        "lever": f"https://jobs.lever.co/{token}/{job_id}/apply",
        "ashby": f"https://jobs.ashbyhq.com/{token}/{job_id}/application",
        "smartrecruiters": f"https://jobs.smartrecruiters.com/{token}/{job_id}",
        "workable": f"https://apply.workable.com/{token}/j/{job_id}/apply/",
        "personio": f"https://{token}.jobs.personio.de/job/{job_id}?language=en",
        "workday": f"https://{token}/{job_id}",
    }.get(ats)
