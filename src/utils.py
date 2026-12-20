from __future__ import annotations

import datetime as dt
import html
import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from src.config import LOG_DIR

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def setup_logging(level: int = logging.INFO) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(LOG_DIR / "agent.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers = [file_handler, console]
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler", "JobSpy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def html_to_text(value: str | None) -> str:
    if not value:
        return ""
    text = BeautifulSoup(html.unescape(value), "html.parser").get_text("\n")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def from_timestamp(value) -> dt.datetime | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1e11:
        v /= 1000
    return dt.datetime.fromtimestamp(v, dt.timezone.utc).replace(tzinfo=None)


def from_iso(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def contains_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![\w+#.]){re.escape(term.lower())}(?![\w+#])", text) is not None


def host_of(url: str | None) -> str | None:
    """'https://www.Acme.com/careers' -> 'acme.com'."""
    if not url or not isinstance(url, str):
        return None
    host = urlparse(url if "//" in url else f"//{url}").hostname or ""
    host = host.lower().removeprefix("www.")
    return host if "." in host else None


def safe_filename(value: str, limit: int = 60) -> str:
    return re.sub(r"[^\w-]+", "_", value).strip("_")[:limit] or "file"
