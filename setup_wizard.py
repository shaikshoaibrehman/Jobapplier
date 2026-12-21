"""First-run wizard: writes .env, creates the database, checks Ollama, Playwright and Telegram."""
from __future__ import annotations

import asyncio
import getpass
import subprocess
import sys

from dotenv import dotenv_values

from src import db
from src.config import DB_PATH, ROOT, ensure_dirs

FIELDS = [
    ("TELEGRAM_BOT_TOKEN", "Telegram bot token (from @BotFather)", True),
    ("TELEGRAM_CHAT_ID", "Telegram chat ID (message your bot, then open api.telegram.org/bot<TOKEN>/getUpdates)", False),
    ("GMAIL_ADDRESS", "Dedicated job-search Gmail address", False),
    ("GMAIL_APP_PASSWORD", "Gmail App Password (16 chars, needs 2FA enabled)", True),
    ("GMAIL_SMTP_PORT", "Gmail SMTP port (587 or 465; the other is tried automatically)", False),
    ("LLM_PROVIDERS", "AI provider(s): 'ollama' on a laptop, 'gemini,groq' on a small server", False),
    ("OLLAMA_HOST", "Ollama host (laptop only)", False),
    ("OLLAMA_MODEL", "Ollama model (laptop only)", False),
    ("GEMINI_API_KEY", "Gemini API key from aistudio.google.com (Enter to skip)", True),
    ("GROQ_API_KEY", "Groq API key from console.groq.com, starts with gsk_ (Enter to skip)", True),
]
DEFAULTS = {"GMAIL_SMTP_PORT": "587", "OLLAMA_HOST": "http://localhost:11434", "OLLAMA_MODEL": "qwen2.5:7b-instruct",
            "LLM_PROVIDERS": "ollama"}


def prompt_env() -> dict[str, str]:
    env_path = ROOT / ".env"
    current = {k: v for k, v in dotenv_values(env_path).items() if v} if env_path.exists() else {}
    values = {}
    print("Press Enter to keep the current value shown in [brackets].\n")
    for key, label, secret in FIELDS:
        existing = current.get(key) or DEFAULTS.get(key, "")
        shown = ("*" * 6 if existing else "") if secret else existing
        ask = getpass.getpass if secret else input
        values[key] = (ask(f"{label} [{shown}]: ").strip() or existing)
    merged = {**current, **values}  # keep settings the wizard doesn't ask about (model lists etc.)
    env_path.write_text("".join(f"{k}={v}\n" for k, v in merged.items()), encoding="utf-8")
    print(f"\nSaved {env_path}")
    return values


async def check_ollama(host: str, model: str) -> None:
    from src.llm.ollama_client import OllamaClient

    ok, msg = await OllamaClient(host, model).health()
    print(f"Ollama: {'OK' if ok else 'PROBLEM - ' + msg}")


async def check_telegram(token: str, chat_id: str) -> None:
    from telegram import Bot

    if not token:
        print("Telegram: skipped (no token)")
        return
    try:
        async with Bot(token) as bot:
            me = await bot.get_me()
            if chat_id:
                await bot.send_message(chat_id, "✅ Job Applier Agent setup complete. Your notifications will arrive here.")
            print(f"Telegram: OK (@{me.username}){'' if chat_id else ' - set TELEGRAM_CHAT_ID to receive messages'}")
    except Exception as exc:
        print(f"Telegram: PROBLEM - {exc}")


def check_playwright() -> None:
    print("Installing/validating Playwright Chromium (one-time download)...")
    result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], capture_output=True, text=True)
    print("Playwright: OK" if result.returncode == 0 else f"Playwright: PROBLEM - {result.stderr[-300:]}")


def check_word() -> None:
    try:
        import win32com.client

        word = win32com.client.DispatchEx("Word.Application")
        word.Quit()
        print("Microsoft Word: found - resumes will be sent as PDF (DOCX kept too)")
    except Exception:
        print("Microsoft Word: not found - resumes will be sent as DOCX only (accepted by all ATS). "
              "Optionally set tailoring.generate_pdf: false in config.yaml")


def main() -> None:
    ensure_dirs()
    values = prompt_env()
    db.init_db(DB_PATH)
    print(f"Database ready: {DB_PATH}")
    if "--no-browser" not in sys.argv:  # the server installer sets up Chromium itself
        check_playwright()
    if sys.platform == "win32":
        check_word()
    if "ollama" in values.get("LLM_PROVIDERS", "ollama").lower():
        print(f"\nNOTE: the Ollama model '{values['OLLAMA_MODEL']}' is a ~4.7 GB download. Pull it on good Wi-Fi "
              f"first:\n  ollama pull {values['OLLAMA_MODEL']}\n")
        asyncio.run(check_ollama(values["OLLAMA_HOST"], values["OLLAMA_MODEL"]))
    else:
        print("\nAI provider: hosted. Check your keys with: python main.py --mode test-llm")
    asyncio.run(check_telegram(values["TELEGRAM_BOT_TOKEN"], values["TELEGRAM_CHAT_ID"]))
    print("\nNext: fill config/profile.yaml and config/config.yaml (keywords), then run:\n"
          "  python main.py --mode search --dry-run\n  python main.py --mode all")


if __name__ == "__main__":
    main()
