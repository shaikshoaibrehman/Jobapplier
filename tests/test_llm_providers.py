"""Hosted AI providers (Gemini, Groq), fallback chain, provider switch, and AI job screening. No real network."""
import asyncio
import json

import httpx
import pytest

from src.config import LlmCfg, Secrets
from src.filtering.ai_screen import AIScreener, decide
from src.llm import providers
from src.llm.ollama_client import LLMError, OllamaClient


def _patch_transport(monkeypatch, handler):
    real = httpx.AsyncClient

    def client(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(providers.httpx, "AsyncClient", client)


def test_gemini_request_format_and_gemma_handling(monkeypatch):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body, request.headers.get("x-goog-api-key")))
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]})

    _patch_transport(monkeypatch, handler)
    flash = providers.GeminiClient("KEY", ["gemini-3.5-flash-lite"])
    assert asyncio.run(flash.json("SYS", "hi")) == {"ok": True}
    path, body, key = seen[-1]
    assert path.endswith("/models/gemini-3.5-flash-lite:generateContent") and key == "KEY"
    assert body["systemInstruction"]["parts"][0]["text"] == "SYS"
    assert body["generationConfig"]["responseMimeType"] == "application/json"

    gemma = providers.GeminiClient("KEY", ["gemma-4-31b-it"])
    asyncio.run(gemma.json("SYS", "hi"))
    _, body, _ = seen[-1]
    assert "systemInstruction" not in body and "responseMimeType" not in body["generationConfig"]
    assert body["contents"][0]["parts"][0]["text"].startswith("SYS")


def test_model_rotation_on_rate_limit_and_fenced_json(monkeypatch):
    def handler(request):
        if "flash-lite" in request.url.path:
            return httpx.Response(429, json={"error": "quota"})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '```json\n{"a": 1}\n```'}]}}]})

    _patch_transport(monkeypatch, handler)
    client = providers.GeminiClient("KEY", ["gemini-3.5-flash-lite", "gemma-4-31b-it"])
    assert asyncio.run(client.json("s", "p")) == {"a": 1} and client.model == "gemma-4-31b-it"


def test_chain_falls_back_from_gemini_to_groq(monkeypatch):
    def handler(request):
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(429)
        assert request.headers["authorization"] == "Bearer gsk_test"
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"via": "groq"}'}}]})

    _patch_transport(monkeypatch, handler)
    llm = providers.make_llm(Secrets(llm_providers="gemini,groq", gemini_api_key="g", groq_api_key="gsk_test"),
                             LlmCfg())
    assert isinstance(llm, providers.ChainLLM)
    assert asyncio.run(llm.json("s", "p")) == {"via": "groq"}


def test_everything_down_raises_llm_error(monkeypatch):
    _patch_transport(monkeypatch, lambda r: httpx.Response(503))
    llm = providers.make_llm(Secrets(llm_providers="gemini,groq", gemini_api_key="g", groq_api_key="k"), LlmCfg())
    with pytest.raises(LLMError):
        asyncio.run(llm.json("s", "p"))


def test_provider_switch_laptop_vs_server():
    assert isinstance(providers.make_llm(Secrets(llm_providers="ollama"), LlmCfg()), OllamaClient)
    assert providers.is_local(Secrets(llm_providers="ollama"))
    server = Secrets(llm_providers="gemini,groq", gemini_api_key="g", groq_api_key="k")
    assert not providers.is_local(server)
    screen = providers.make_llm(server, LlmCfg(), purpose="screen")
    assert screen.clients[0].models[0].startswith("gemma")  # biggest free daily limit for many screening calls
    only_groq = providers.make_llm(Secrets(llm_providers="gemini,groq", groq_api_key="k"), LlmCfg())
    assert isinstance(only_groq, providers.OpenAICompatClient)  # gemini skipped: no key


# ---------- AI job screening ----------
def test_screening_decisions(prof):
    prof.languages = ["English", "Hindi"]
    ok = {"languages_required": ["English"], "min_years": 3, "visa": "yes", "role_matches": True, "blockers": []}
    assert decide(ok, prof, 1) is None
    assert decide({**ok, "languages_required": ["German (C1)"]}, prof, 1) == "requires German (C1)"
    assert decide({**ok, "min_years": 8}, prof, 1) == "requires 8+ years"
    assert decide({**ok, "min_years": 5}, prof, 1) is None  # 3 years + 1 round-up + 1 tolerance
    assert decide({**ok, "visa": "no"}, prof, 1) == "no visa sponsorship"
    assert decide({**ok, "role_matches": False}, prof, 1) == "not a matching role"
    assert decide({**ok, "blockers": ["Active security clearance"]}, prof, 1) == "Active security clearance"
    assert decide({**ok, "min_years": True}, prof, 1) is None  # bad model output ignored


def test_screener_limits_and_never_blocks_when_ai_down(prof):
    class Down:
        async def json(self, *a, **k):
            raise LLMError("offline")

    s = AIScreener(Down(), prof, ["Backend Engineer"], 1, max_per_cycle=2)
    assert asyncio.run(s.check("T", "C", "L", "desc")) is None  # AI down -> keep job
    assert s.used == 1
    asyncio.run(s.check("T", "C", "L", "desc"))
    asyncio.run(s.check("T", "C", "L", "desc"))
    assert s.used == 2  # capped per cycle


def test_search_uses_screener(memdb, prof):
    from src.config import AppConfig, visa_patterns
    from src.filtering.visa import VisaDetector
    from src.models import JobListing
    from src.sources.orchestrator import SearchOrchestrator

    class Screener:
        def reset(self):
            pass

        async def check(self, title, company, location, description):
            return "requires German" if "Deutsch" in description else None

    cfg = AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"], "ats_polling": False,
                                               "boards": [], "ats_discovery_per_cycle": 0}})
    s = SearchOrchestrator(cfg, prof, VisaDetector(visa_patterns()), Screener())
    base = dict(source="linkedin", title="Backend Engineer", location="Berlin, Germany")
    listings = [
        JobListing(url="u1", company="A", description="Python Django AWS. Visa sponsorship. Fließend Deutsch.", **base),
        JobListing(url="u2", company="B", description="Python Django AWS. Visa sponsorship provided.", **base)]

    async def collect(report):
        return listings

    s.collect = collect
    report = asyncio.run(s.run())
    assert [j.company for j in report.queued] == ["B"] and report.ai_rejected == 1


def test_blocked_or_empty_response_rotates_to_next_model(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if "flash-lite" in request.url.path:
            return httpx.Response(200, json={"candidates": []})  # safety block
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": 1}'}]}}]})

    _patch_transport(monkeypatch, handler)
    client = providers.GeminiClient("KEY", ["gemini-3.5-flash-lite", "gemma-4-31b-it"])
    assert asyncio.run(client.json("s", "p")) == {"ok": 1}
    assert any("gemma-4-31b-it" in c for c in calls) and client.model == "gemma-4-31b-it"

    _patch_transport(monkeypatch, lambda r: httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}))
    with pytest.raises(LLMError, match="empty response"):
        asyncio.run(providers.OpenAICompatClient(providers.GROQ_URL, "k", ["m1", "m2"]).json("s", "p"))


def test_gmail_login_hangup_is_reported_as_credentials_problem(monkeypatch):
    import smtplib

    from src.applying import email_apply
    from src.config import Secrets

    class HangsUpAtLogin:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, *a, **k):
            pass

        def login(self, *a):
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    monkeypatch.setattr(email_apply.smtplib, "SMTP", HangsUpAtLogin)
    monkeypatch.setattr(email_apply.smtplib, "SMTP_SSL", HangsUpAtLogin)
    s = Secrets(gmail_address="me@gmail.com", gmail_app_password="abcdefghijklmnop")
    with pytest.raises(email_apply.SmtpBlocked, match="closed it at login"):
        email_apply._send(s, "me@gmail.com", "s", "b", None)
    with pytest.raises(smtplib.SMTPAuthenticationError, match="empty"):
        email_apply._send(Secrets(gmail_address="me@gmail.com", gmail_app_password=""), "x@y.com", "s", "b", None)


def test_reasoning_model_think_block_is_stripped(monkeypatch):
    reply = '<think>The user wants JSON {not this}</think>\n{"ok": true}'
    _patch_transport(monkeypatch, lambda r: httpx.Response(200, json={"choices": [{"message": {"content": reply}}]}))
    client = providers.OpenAICompatClient(providers.GROQ_URL, "k", ["qwen/qwen3.8-27b"])
    assert asyncio.run(client.json("s", "p")) == {"ok": True}
