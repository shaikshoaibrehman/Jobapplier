"""Apply by email when a job says "send your CV to ...": detect address, compose, send via Gmail SMTP."""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path

from src.config import Profile, Secrets
from src.llm import prompts
from src.llm.ollama_client import LLMError, OllamaClient

log = logging.getLogger(__name__)

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_APPLY_CONTEXT = re.compile(r"(apply|application|send|submit|email|e-mail|cv|resume|résumé|forward|contact)", re.I)
_IGNORE = re.compile(r"(no-?reply|donotreply|privacy|gdpr|dpo|abuse|support|unsubscribe|example\.|sentry|"
                     r"\.png|\.jpg|\.gif|legal|security|press|media|accessibility|accommodation|investor)", re.I)


def detect_apply_email(description: str, extra: list[str] | None = None) -> str | None:
    """Return the most likely application email address in a job description, if any."""
    candidates: list[tuple[int, str]] = []
    for m in _EMAIL.finditer(description or ""):
        addr = m.group(0).rstrip(".")
        if _IGNORE.search(addr):
            continue
        window = description[max(0, m.start() - 120): m.start()]
        score = 2 if _APPLY_CONTEXT.search(window) else 0
        if re.match(r"(careers?|jobs?|hr|recruit|talent|hiring|apply|cv|resume)", addr, re.I):
            score += 1
        candidates.append((score, addr))
    for addr in extra or []:
        if not _IGNORE.search(addr):
            candidates.append((1, addr.strip()))
    candidates = [c for c in candidates if c[0] > 0]
    return max(candidates, key=lambda c: c[0])[1] if candidates else None


async def compose(llm: OllamaClient, prof: Profile, job, years_text: str, keywords: list[str],
                  cover_letter: str | None = None) -> tuple[str, str]:
    signature = "\n".join(filter(None, [prof.name, prof.phone, prof.email, prof.linkedin]))
    footer = f"\n\n{prof.visa_note.strip()}" if prof.visa_note.strip() else ""
    if cover_letter:  # the job's cover letter already covers role, strengths, relocation and visa
        return f"Application for {job.title} – {prof.name}", f"{cover_letter.strip()}\n\nKind regards,\n{signature}"
    try:
        data = await llm.json(prompts.EMAIL_SYSTEM, prompts.EMAIL_PROMPT.format(
            location=prof.location, title=job.title, company=job.company, job_location=job.location_raw,
            keywords=", ".join(keywords[:12]), name=prof.name, years_text=years_text, summary=prof.summary,
        ))
        subject, body = str(data.get("subject", "")).strip(), str(data.get("body", "")).strip()
        if subject and body:
            body = re.split(r"\n\s*(best regards|kind regards|regards|sincerely)[,\s]*\n", body, flags=re.I)[0].rstrip()
            return subject, f"{body}{footer}\n\nKind regards,\n{signature}"
    except LLMError as exc:
        log.info("Email compose fell back to template: %s", exc)
    subject = f"Application for {job.title} – {prof.name}"
    body = (
        f"Dear Hiring Team,\n\nI am writing to apply for the {job.title} position at {job.company}. "
        f"I am a {prof.headline or 'software professional'} with {years_text} of experience. "
        f"{prof.summary.strip()}\n\nI am based in {prof.location} and am open to relocation. "
        f"My resume tailored to this role is attached. I would welcome the opportunity to discuss how I can contribute."
        f"{footer or ' I will require visa sponsorship.'}\n\nKind regards,\n{signature}"
    )
    return subject, body


def _send(secrets: Secrets, to: str, subject: str, body: str, attachment: Path | None,
          in_reply_to: str | None = None) -> str:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = secrets.gmail_address, to, subject
    msg["Message-ID"] = make_msgid(domain="gmail.com")
    if in_reply_to:  # keeps a follow-up in the same thread for the recipient
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg.set_content(body)
    if attachment:
        ctype, _ = mimetypes.guess_type(attachment.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(attachment.read_bytes(), maintype=maintype, subtype=subtype, filename=attachment.name)
    if not secrets.gmail_app_password.strip():
        raise smtplib.SMTPAuthenticationError(535, b"GMAIL_APP_PASSWORD in .env is empty: it must be the "
                                                   b"16-letter Google App Password")
    ports = [secrets.gmail_smtp_port] + [p for p in (587, 465) if p != secrets.gmail_smtp_port]
    last_error: Exception | None = None
    for port in ports:
        try:
            _smtp_send(secrets, msg, port)
            return msg["Message-ID"]
        except (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused,
                smtplib.SMTPDataError):
            raise  # answers from Gmail itself: another port gives the same answer
        except (OSError, smtplib.SMTPException) as exc:
            log.warning("SMTP port %s failed (%s), trying next port", port, exc)
            last_error = exc
    if isinstance(last_error, SmtpLoginClosed):
        raise SmtpBlocked("Gmail accepted the connection but closed it at login. Usually the App Password is wrong "
                          "or was revoked, or Google blocked this sign-in (check that Gmail inbox for a 'security "
                          "alert' and confirm it was you). Create a new App Password and put it in .env.") \
            from last_error
    if isinstance(last_error, (smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError)):
        raise SmtpBlocked("Gmail connection was cut on ports 587 and 465. This network is most likely blocking or "
                          "inspecting email traffic (common on office/VPN networks). Run python main.py --mode "
                          "test-email for a diagnosis.") from last_error
    raise last_error


class SmtpBlocked(RuntimeError):
    pass


class SmtpLoginClosed(smtplib.SMTPServerDisconnected):
    """Connected and TLS worked, but Gmail hung up at AUTH: a credentials/account problem, not the network."""


def diagnose(secrets: Secrets) -> list[str]:
    """Plain-language checks for why Gmail sending fails: credentials format, reachability, TLS interception."""
    import socket
    import ssl

    out = []
    password = secrets.gmail_app_password.replace(" ", "")
    if not secrets.gmail_address.lower().endswith(("@gmail.com", "@googlemail.com")):
        out.append(f"! GMAIL_ADDRESS '{secrets.gmail_address}' is not a Gmail address.")
    if len(password) != 16 or not password.isalpha():
        out.append("! GMAIL_APP_PASSWORD should be the 16-letter App Password (Google Account > Security > "
                   "App passwords), not your normal Gmail password.")
    for port in (465, 587):
        try:
            with socket.create_connection(("smtp.gmail.com", port), timeout=15) as sock:
                if port == 465:
                    with ssl.create_default_context().wrap_socket(sock, server_hostname="smtp.gmail.com") as tls:
                        issuer = dict(x[0] for x in tls.getpeercert()["issuer"]).get("organizationName", "?")
                else:
                    with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as smtp:
                        smtp.starttls(context=ssl.create_default_context())
                        issuer = dict(x[0] for x in smtp.sock.getpeercert()["issuer"]).get("organizationName", "?")
            verdict = "OK (Google)" if "google" in issuer.lower() else \
                f"INTERCEPTED: certificate issued by '{issuer}', not Google - this network inspects email traffic"
            out.append(f"port {port}: reachable, TLS {verdict}")
        except ssl.SSLCertVerificationError as exc:
            out.append(f"port {port}: TLS certificate not trusted ({exc.verify_message}) - network intercepts email")
        except Exception as exc:  # a diagnosis must never crash
            out.append(f"port {port}: cannot connect ({type(exc).__name__}: {exc}) - port blocked on this network")
    if all("TLS OK" in line for line in out if line.startswith("port")):
        out.append("Network is fine. If sending still fails at login: create a new Google App Password "
                   "(myaccount.google.com/apppasswords) and check the Gmail inbox for a 'security alert'.")
    return out


def _login(smtp: smtplib.SMTP, secrets: Secrets) -> None:
    try:
        smtp.login(secrets.gmail_address, secrets.gmail_app_password.replace(" ", ""))
    except smtplib.SMTPServerDisconnected as exc:
        raise SmtpLoginClosed(str(exc)) from exc


def _smtp_send(secrets: Secrets, msg: EmailMessage, port: int) -> None:
    if port == 465:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
            _login(smtp, secrets)
            smtp.send_message(msg)
        return
    with smtplib.SMTP("smtp.gmail.com", port, timeout=60) as smtp:
        smtp.starttls()
        _login(smtp, secrets)
        smtp.send_message(msg)


def email_domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower().strip()


async def send(secrets: Secrets, to: str, subject: str, body: str, attachment: Path | None,
               in_reply_to: str | None = None) -> str:
    if not (secrets.gmail_address and secrets.gmail_app_password):
        raise RuntimeError("GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set in .env")
    return await asyncio.to_thread(_send, secrets, to, subject, body, attachment, in_reply_to)


def keywords_of(resume) -> list[str]:
    return json.loads(resume.keywords_added or "[]") if resume else []
