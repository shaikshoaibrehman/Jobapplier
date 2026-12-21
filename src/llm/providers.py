"""Hosted LLM providers (Gemini, Groq) and a fallback chain, so the agent can run on a small server.

LLM_PROVIDERS in .env picks the order, e.g. "gemini,groq". Each provider tries its models in order; a model that
answers 429 (rate/daily limit) or 5xx is skipped for a while and the next model/provider is used. If everything
fails, callers fall back to the base resume / templates (no AI), exactly as when Ollama is down.
"""
from __future__ import annotations

import logging
import time

import httpx

from src.llm.ollama_client import BaseLLM, LLMError, OllamaClient

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 90  # after a 429/5xx a model is skipped this long (daily limits keep failing -> stays skipped)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
GROQ_URL = "https://api.groq.com/openai/v1"


class _ModelRotation(BaseLLM):
    """Tries self.models in order, skipping models that recently hit limits."""

    def __init__(self, models: list[str], timeout: int):
        self.models = [m.strip() for m in models if m and m.strip()]
        self.model = self.models[0] if self.models else ""
        self.timeout = timeout
        self._cooling: dict[str, float] = {}

    async def _call(self, client: httpx.AsyncClient, model: str, system: str, prompt: str, as_json: bool):
        raise NotImplementedError

    async def _chat(self, system: str, prompt: str, as_json: bool) -> str:
        errors = []
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for model in self.models:
                if self._cooling.get(model, 0) > time.monotonic():
                    errors.append(f"{model}: cooling down")
                    continue
                try:
                    resp, text = await self._call(client, model, system, prompt, as_json)
                except httpx.HTTPError as exc:
                    errors.append(f"{model}: {type(exc).__name__}")
                    continue
                if resp.status_code == 429 or resp.status_code >= 500:
                    self._cooling[model] = time.monotonic() + COOLDOWN_SECONDS
                    errors.append(f"{model}: HTTP {resp.status_code}")
                    continue
                if resp.status_code >= 400:
                    errors.append(f"{model}: HTTP {resp.status_code} {resp.text[:150]}")
                    continue  # e.g. model not available for this key -> try the next one
                if text is None:
                    errors.append(f"{model}: empty response (safety filter?)")
                    continue
                self.model = model
                return text
        raise LLMError(f"{type(self).__name__}: " + "; ".join(errors))


class GeminiClient(_ModelRotation):
    """Google AI Studio (Gemini API) native REST. Gemma models get the system prompt inside the user message and
    no JSON mime type, since they don't support those options."""

    def __init__(self, api_key: str, models: list[str], timeout: int = 120, temperature: float = 0.3,
                 max_tokens: int = 1500):
        super().__init__(models, timeout)
        self.api_key, self.temperature, self.max_tokens = api_key, temperature, max_tokens

    async def _call(self, client, model, system, prompt, as_json):
        gemma = model.lower().startswith("gemma")
        body: dict = {
            "contents": [{"role": "user", "parts": [{"text": f"{system}\n\n{prompt}" if gemma else prompt}]}],
            "generationConfig": {"temperature": self.temperature, "maxOutputTokens": self.max_tokens},
        }
        if not gemma:
            body["systemInstruction"] = {"parts": [{"text": system}]}
            if as_json:
                body["generationConfig"]["responseMimeType"] = "application/json"
        resp = await client.post(f"{GEMINI_URL}/models/{model}:generateContent",
                                 headers={"x-goog-api-key": self.api_key}, json=body)
        if resp.status_code >= 400:
            return resp, ""
        parts = (((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return resp, text or None  # safety block ({"candidates": []}) / empty answer -> try the next model

    async def health(self) -> tuple[bool, str]:
        if not self.api_key:
            return False, "GEMINI_API_KEY is not set in .env"
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(f"{GEMINI_URL}/models", headers={"x-goog-api-key": self.api_key})
        except httpx.HTTPError as exc:
            return False, f"Gemini API not reachable: {exc}"
        if resp.status_code in (400, 401, 403):
            return False, "Gemini API key rejected - check GEMINI_API_KEY in .env"
        return (True, "ok") if resp.status_code < 400 else (False, f"Gemini API HTTP {resp.status_code}")


class OpenAICompatClient(_ModelRotation):
    """Groq (and other OpenAI-style APIs)."""

    def __init__(self, base_url: str, api_key: str, models: list[str], timeout: int = 120,
                 temperature: float = 0.3, max_tokens: int = 1500, name: str = "Groq"):
        super().__init__(models, timeout)
        self.base_url, self.api_key, self.name = base_url.rstrip("/"), api_key, name
        self.temperature, self.max_tokens = temperature, max_tokens

    async def _call(self, client, model, system, prompt, as_json):
        payload = {"model": model, "temperature": self.temperature, "max_tokens": self.max_tokens,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if as_json:
            payload["response_format"] = {"type": "json_object"}
        resp = await client.post(f"{self.base_url}/chat/completions",
                                 headers={"Authorization": f"Bearer {self.api_key}"}, json=payload)
        if resp.status_code >= 400:
            return resp, ""
        choices = resp.json().get("choices") or [{}]
        return resp, (choices[0].get("message") or {}).get("content") or None  # empty -> next model

    async def health(self) -> tuple[bool, str]:
        if not self.api_key:
            return False, f"{self.name} API key is not set in .env"
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(f"{self.base_url}/models", headers={"Authorization": f"Bearer {self.api_key}"})
        except httpx.HTTPError as exc:
            return False, f"{self.name} API not reachable: {exc}"
        if resp.status_code in (401, 403):
            return False, f"{self.name} API key rejected - check it in .env"
        return (True, "ok") if resp.status_code < 400 else (False, f"{self.name} API HTTP {resp.status_code}")


class ChainLLM(BaseLLM):
    """Providers in order: the first that answers wins."""

    def __init__(self, clients: list[BaseLLM]):
        self.clients = clients
        self.model = clients[0].model if clients else ""

    async def _chat(self, system: str, prompt: str, as_json: bool) -> str:
        errors = []
        for client in self.clients:
            try:
                text = await client._chat(system, prompt, as_json)
                self.model = client.model
                return text
            except LLMError as exc:
                errors.append(str(exc))
        raise LLMError(" | ".join(errors) or "no LLM provider configured")

    async def health(self) -> tuple[bool, str]:
        results = [await c.health() for c in self.clients]
        if any(ok for ok, _ in results):
            return True, "ok"
        return False, "; ".join(msg for _, msg in results) or "no LLM provider configured"


def _split(value: str) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def make_llm(secrets, cfg, purpose: str = "write") -> BaseLLM:
    """purpose 'write' (resumes, emails, answers) or 'screen' (AI job screening: many calls, so the models with
    the largest free daily limits go first)."""
    providers = _split(secrets.llm_providers.lower()) or ["ollama"]
    clients: list[BaseLLM] = []
    for p in providers:
        if p == "ollama":
            clients.append(OllamaClient(secrets.ollama_host, secrets.ollama_model, cfg.timeout_seconds,
                                        cfg.temperature, cfg.num_ctx, cfg.num_predict, cfg.keep_alive))
        elif p == "gemini" and secrets.gemini_api_key:
            models = _split(secrets.gemini_screen_models if purpose == "screen" else secrets.gemini_models)
            clients.append(GeminiClient(secrets.gemini_api_key, models, min(cfg.timeout_seconds, 120),
                                        cfg.temperature, cfg.num_predict + 300))
        elif p == "groq" and secrets.groq_api_key:
            models = _split(secrets.groq_screen_models if purpose == "screen" else secrets.groq_models)
            clients.append(OpenAICompatClient(GROQ_URL, secrets.groq_api_key, models, min(cfg.timeout_seconds, 120),
                                              cfg.temperature, cfg.num_predict + 300))
        else:
            log.warning("LLM provider '%s' skipped (unknown, or its API key is missing in .env)", p)
    return clients[0] if len(clients) == 1 else ChainLLM(clients)


def is_local(secrets) -> bool:
    return (_split(secrets.llm_providers.lower()) or ["ollama"])[0] == "ollama"
