from __future__ import annotations

import json
import logging

import httpx

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


class BaseLLM:
    """Shared JSON/text helpers; subclasses implement _chat() and health()."""
    model = ""

    async def _chat(self, system: str, prompt: str, as_json: bool) -> str:
        raise NotImplementedError

    async def json(self, system: str, prompt: str, retries: int = 2) -> dict:
        last = None
        # Retries are for malformed JSON only. Network/HTTP failures raise LLMError at once: when the LLM is down
        # or busy, waiting 3x the timeout would stall the apply cycle; callers fall back to the base resume instead.
        for _ in range(retries + 1):
            content = await self._chat(system, prompt, as_json=True)
            try:
                data = json.loads(_strip_fences(content))
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError as exc:
                last = exc
            log.debug("LLM returned invalid JSON, retrying: %s", content[:200])
        raise LLMError(f"LLM did not return valid JSON: {last}")

    async def text(self, system: str, prompt: str) -> str:
        return (await self._chat(system, prompt, as_json=False)).strip()

    async def health(self) -> tuple[bool, str]:
        raise NotImplementedError


def _strip_fences(text: str) -> str:
    """Models without a JSON mode often wrap JSON in ```json fences; reasoning models (Qwen3, DeepSeek) may put a
    <think>...</think> section before the answer."""
    text = (text or "").strip()
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1].strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text.strip()


class OllamaClient(BaseLLM):
    def __init__(self, host: str, model: str, timeout: int = 240, temperature: float = 0.3, num_ctx: int = 4096,
                 num_predict: int = 1200, keep_alive: str = "30m"):
        self.host, self.model = host.rstrip("/"), model
        self.timeout, self.temperature, self.num_ctx = timeout, temperature, num_ctx
        self.num_predict, self.keep_alive = num_predict, keep_alive

    async def _chat(self, system: str, prompt: str, as_json: bool) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "stream": False,
            # keep_alive: stay loaded between jobs (default unloads after 5 min; reloading costs 10-30 s).
            # num_predict caps the answer so a rambling model can't take minutes on one job.
            "keep_alive": self.keep_alive,
            "options": {"temperature": self.temperature, "num_ctx": self.num_ctx, "num_predict": self.num_predict},
        }
        if as_json:
            payload["format"] = "json"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(f"{self.host}/api/chat", json=payload)
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama request failed: {exc}") from exc
        return resp.json().get("message", {}).get("content", "")

    async def health(self) -> tuple[bool, str]:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self.host}/api/tags")
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            return False, f"Ollama not reachable at {self.host}: {exc}"
        models = [m.get("name", "") for m in resp.json().get("models", [])]
        if not any(m == self.model or m.split(":")[0] == self.model for m in models):
            return False, f"Model '{self.model}' not pulled. Run: ollama pull {self.model}"
        return True, "ok"
