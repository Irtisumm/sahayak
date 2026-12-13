"""LLM routing: LiteLLM + Ollama/cloud; FakeLLM is test-only.

The bot must never crash because no LLM is available, but it must ALSO never
send the ``[fake]`` echo to a real user: under ``auto`` / ``local`` / ``cloud``
the router raises :class:`LLMUnavailable` when no live provider answers, and
the caller (chat handler) degrades to a deterministic memory/tool answer or an
honest Bengali notice. ``FakeLLM`` only runs when ``llm_mode=fake`` (unit tests).
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Literal

import httpx
import structlog
from pydantic import BaseModel

from core.config import Settings

log = structlog.get_logger("core.models.llm_router")

_Alias = Literal["fast", "smart"]

# Ollama can be slow to answer /api/tags while it loads a model into memory or
# discovers GPUs (~77 s worst case, live-verified 2026-12-12), so a negative
# availability reading is cached much more briefly than a positive one.
_TAGS_TIMEOUT_SECONDS = 5.0
_POSITIVE_CACHE_SECONDS = 60.0
_NEGATIVE_CACHE_SECONDS = 15.0

# Thinking models spend part of num_predict on reasoning; the answer still
# gets its full budget on top (qwen3:4b live: ~1k thinking tokens for a
# one-line Bengali answer).
_THINK_TOKEN_HEADROOM = 512


class LLMResult(BaseModel):
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class LLMUnavailable(RuntimeError):
    """No live model answered; the caller must degrade gracefully (never fake)."""


class LLMClient:
    def __init__(
        self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._local_ok: bool | None = None
        self._local_checked_at: float = 0.0
        self._warned: set[str] = set()
        self.last_error: str | None = None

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
            raise LLMUnavailable("Ollama reachable না এবং cloud কনফিগার করা নেই")
        if mode == "local":
            if await self._local_available():
                return "local"
            raise LLMUnavailable(f"Ollama reachable না: {self.settings.ollama_base_url}")
        if mode == "cloud":
            if self._cloud_configured():
                return "cloud"
            raise LLMUnavailable("cloud LLM কনফিগার করা নেই")
        return "fake"  # explicit test mode only

    async def _dispatch(
        self, mode: str, alias: _Alias, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        if mode == "fake":
            return self._fake(messages)
        providers = {"local": ["local"], "cloud": ["cloud"]}.get(mode, [])
        last_error = "unknown"
        for provider in providers:
            try:
                return await self._retry(provider, alias, messages, max_tokens)
            except Exception as exc:
                self.last_error = str(exc)
                self._warn_once("llm.fallback", provider=provider, reason=str(exc))
                last_error = str(exc)
        raise LLMUnavailable(f"no live provider answered after retries: {last_error}")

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
        # Direct Ollama /api/chat call (not LiteLLM). Live-verified 2026-12-12 on
        # Ollama 0.40.22 + qwen3:4b: ``think:false`` is BROKEN for this model —
        # it fuses the English reasoning into ``content`` without <think> tags,
        # so the bot replied with full reasoning (STEP 02B known issue). With
        # ``think:true`` the server separates reasoning into a ``thinking``
        # field and keeps ``content`` clean, so we request thinking and discard
        # that field — the router must never send reasoning to the user.
        # Thinking tokens count against num_predict, hence the answer headroom.
        model = self.settings.llm_model_fast if alias == "fast" else self.settings.llm_model_smart
        ollama_model = model.removeprefix("ollama_chat/").removeprefix("ollama/")
        payload: dict[str, Any] = {
            "model": ollama_model,
            "messages": messages,
            "stream": False,
            "think": True,
            "options": {"num_predict": max_tokens + _THINK_TOKEN_HEADROOM},
        }
        url = f"{self.settings.ollama_base_url.rstrip('/')}/api/chat"
        async with httpx.AsyncClient(
            timeout=self.settings.llm_timeout_seconds, transport=self._transport
        ) as client:
            response = await client.post(url, json=payload)
            if response.status_code == 400 and "think" in response.text.lower():
                # Non-thinking local model (e.g. gemma3): retry without the flag.
                payload.pop("think")
                response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
        message = data.get("message") or {}
        text = _strip_thinking(str(message.get("content") or ""))
        input_tokens = int(data.get("prompt_eval_count") or 0)
        output_tokens = int(data.get("eval_count") or 0)
        return model, text, input_tokens, output_tokens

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
        if self._local_checked_at:
            age = now - self._local_checked_at
            cache_for = _POSITIVE_CACHE_SECONDS if self._local_ok else _NEGATIVE_CACHE_SECONDS
            if age < cache_for:
                return bool(self._local_ok)
        self._local_checked_at = now
        try:
            async with httpx.AsyncClient(
                timeout=_TAGS_TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                response = await client.get(f"{self.settings.ollama_base_url}/api/tags")
            self._local_ok = response.status_code == 200
        except Exception:
            self._local_ok = False
        if not self._local_ok:
            self._warn_once("llm.local_unavailable")
        return bool(self._local_ok)

    def _cloud_configured(self) -> bool:
        return bool(self.settings.llm_model_cloud and self.settings.openrouter_api_key)

    def _warn_once(self, event: str, **kwargs: Any) -> None:
        if event not in self._warned:
            self._warned.add(event)
            log.warning(event, **kwargs)


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return str(msg.get("content") or "")
    return ""


_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def _strip_thinking(text: str) -> str:
    """Remove qwen3 ``<think>…</think>`` reasoning blocks from a completion.

    Thinking models can leak their chain-of-thought into the visible ``content``
    field. Each ``<think>…</think>`` block — plus any whitespace/newline that
    trails it — is dropped before returning the text.
    """
    return _THINK_BLOCK.sub("", text).strip()


def _from_response(response: Any) -> tuple[str, str, int, int]:
    choice = response.choices[0]
    message = choice.message
    text = _strip_thinking(getattr(message, "content", None) or "")
    if not text:
        # Safety net: some thinking models return the answer in reasoning fields
        # when `think` was on. Never send an empty reply.
        fallback = getattr(message, "reasoning_content", None) or getattr(message, "thinking", None)
        text = _strip_thinking(str(fallback or ""))
    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    return str(getattr(response, "model", "unknown")), text, input_tokens, output_tokens
