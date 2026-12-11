"""LLM routing: LiteLLM + Ollama/cloud with a deterministic FakeLLM fallback.

The bot must never crash because no LLM is available: the fallback chain is
local → cloud → fake (auto), and FakeLLM is used whenever the selected provider
is unreachable.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

import httpx
import structlog
from pydantic import BaseModel

from core.config import Settings

log = structlog.get_logger("core.models.llm_router")

_Alias = Literal["fast", "smart"]


class LLMResult(BaseModel):
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class LLMClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._local_ok: bool | None = None
        self._local_checked_at: float = 0.0
        self._warned_fallback = False

    async def complete(
        self,
        alias: _Alias,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 800,
        mode_override: str | None = None,
    ) -> LLMResult:
        start = time.monotonic()
        mode = await self._resolve_mode(mode_override)
        model, text, input_tokens, output_tokens = await self._dispatch(
            mode, alias, messages, max_tokens
        )
        return LLMResult(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    async def _resolve_mode(self, override: str | None) -> str:
        mode = override or self.settings.llm_mode
        if mode == "auto":
            if await self._local_available():
                return "local"
            if self._cloud_configured():
                return "cloud"
            return "fake"
        if mode == "local":
            return "local" if await self._local_available() else "fake"
        if mode == "cloud":
            return "cloud" if self._cloud_configured() else "fake"
        return "fake"

    async def _dispatch(
        self, mode: str, alias: _Alias, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        providers = {"local": ["local", "fake"], "cloud": ["cloud", "fake"]}.get(mode, ["fake"])
        for provider in providers:
            try:
                return await self._retry(provider, alias, messages, max_tokens)
            except Exception:
                if provider != "fake":
                    self._warn_once("llm.provider_failed", provider=provider)
        return self._fake(messages)

    async def _complete_provider(
        self, provider: str, alias: _Alias, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        if provider == "local":
            return await self._complete_local(alias, messages, max_tokens)
        if provider == "cloud":
            return await self._complete_cloud(messages, max_tokens)
        return self._fake(messages)

    async def _complete_local(
        self, alias: _Alias, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        import litellm

        model = self.settings.llm_model_fast if alias == "fast" else self.settings.llm_model_smart
        response = await litellm.acompletion(
            model=model,
            messages=messages,
            api_base="http://localhost:11434",
            max_tokens=max_tokens,
            timeout=self.settings.llm_timeout_seconds,
        )
        return _from_response(response)

    async def _complete_cloud(
        self, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        import litellm

        model = self.settings.llm_model_cloud  # not None when configured
        response = await litellm.acompletion(
            model=model,
            messages=messages,
            api_key=self.settings.openrouter_api_key,
            api_base="https://openrouter.ai/api/v1",
            max_tokens=max_tokens,
            timeout=self.settings.llm_timeout_seconds,
        )
        return _from_response(response)

    def _fake(self, messages: list[dict[str, Any]]) -> tuple[str, str, int, int]:
        last = _last_user_text(messages)
        return "fake", f"[fake] আপনি লিখেছেন: {last}", 0, 0

    async def _retry(
        self,
        provider: str,
        alias: _Alias,
        messages: list[dict[str, Any]],
        max_tokens: int,
        attempts: int = 3,
    ) -> tuple[str, str, int, int]:
        for i in range(attempts):
            try:
                return await self._complete_provider(provider, alias, messages, max_tokens)
            except Exception:
                if i == attempts - 1:
                    raise
                await asyncio.sleep(0.5 * (2**i))
        raise RuntimeError("unreachable")

    async def _local_available(self) -> bool:
        now = time.monotonic()
        if self._local_checked_at and now - self._local_checked_at < 60:
            return bool(self._local_ok)
        self._local_checked_at = now
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get("http://localhost:11434/api/tags")
            self._local_ok = response.status_code == 200
        except Exception:
            self._local_ok = False
        if not self._local_ok:
            self._warn_once("llm.local_unavailable")
        return bool(self._local_ok)

    def _cloud_configured(self) -> bool:
        return bool(self.settings.llm_model_cloud and self.settings.openrouter_api_key)

    def _warn_once(self, event: str, **kwargs: Any) -> None:
        if not self._warned_fallback:
            log.warning(event, **kwargs)
            self._warned_fallback = True


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return str(msg.get("content") or "")
    return ""


def _from_response(response: Any) -> tuple[str, str, int, int]:
    choice = response.choices[0]
    text = (choice.message.content or "").strip()
    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    return str(getattr(response, "model", "unknown")), text, input_tokens, output_tokens
