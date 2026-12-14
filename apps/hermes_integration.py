"""Telegram pipeline -> Hermes bridge integration (client side).

``HermesIntegration.smart_reply`` is the single entry point for a message that
needs intelligent processing:

1. read-only memory lookup via :mod:`core.memory_readonly` (owner-scoped);
2. prompt assembly with the memory context injected into the system message;
3. OpenAI-compatible call to the loopback Sahayak Model Bridge
   (``POST {url}/chat/completions`` with ``Authorization: Bearer <token>``),
   which fronts ``qwen3.7-flash`` (``sahayak-qwen37-flash``);
4. fail-open: when the bridge is unreachable, unauthorized, returns a non-200
   or an empty completion, the reply falls back to the EXISTING deterministic
   pipeline (clock / arithmetic / tools / memory recall). A failure here never
   raises and therefore never crashes the bot.

No inference is performed by this module itself; it only speaks HTTP to the
bridge. The bridge owns provider credentials and the request budget.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.engine import make_url

from apps.bridge import (
    _OLLAMA_DOWN_NOTICE,
    deterministic_local_answer,
    deterministic_recall_answer,
    deterministic_tool_answer,
)
from core.db.models import ChannelIdentity, Conversation, User
from core.memory_readonly import render_context, search
from core.tools.registry import build_default_registry

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.hermes_integration")

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8791/v1"
DEFAULT_BRIDGE_MODEL = "sahayak-qwen37-flash"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_TOKENS = 1024

MEMORY_CONTEXT_HEADER = "[Relevant Memory]"


class BridgeUnreachable(RuntimeError):
    """The bridge could not serve the request; the caller falls back."""


@dataclass(frozen=True, slots=True)
class HermesBridgeConfig:
    """Client view of the loopback bridge (token + URL, plus model bounds)."""

    token: str
    url: str = DEFAULT_BRIDGE_URL
    model: str = DEFAULT_BRIDGE_MODEL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_tokens: int = DEFAULT_MAX_TOKENS

    @classmethod
    def from_env(cls) -> HermesBridgeConfig:
        """Build from ``SAHAYAK_BRIDGE_TOKEN`` / URL / MODEL environment vars."""
        return cls(
            token=os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip(),
            url=os.environ.get("SAHAYAK_BRIDGE_URL", DEFAULT_BRIDGE_URL).strip()
            or DEFAULT_BRIDGE_URL,
            model=os.environ.get("SAHAYAK_BRIDGE_MODEL", DEFAULT_BRIDGE_MODEL).strip()
            or DEFAULT_BRIDGE_MODEL,
        )


def _sqlite_path(database_url: str) -> Path | None:
    """Filesystem path for a SQLite URL; ``None`` for any other backend/memory."""
    try:
        url = make_url(database_url)
    except Exception:
        return None
    if url.get_backend_name() != "sqlite":
        return None
    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return None
    return Path(database)


class HermesIntegration:
    """Routes intelligent Telegram turns through the Sahayak Model Bridge."""

    def __init__(
        self,
        deps: Deps,
        bridge: HermesBridgeConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        owner_id: str | None = None,
    ) -> None:
        self._deps = deps
        self._bridge = bridge if bridge is not None else HermesBridgeConfig.from_env()
        self._transport = transport
        self._client = client
        self._owner_id = owner_id

    @property
    def bridge_config(self) -> HermesBridgeConfig:
        return self._bridge

    # ── public entry point ─────────────────────────────────────────────────
    async def smart_reply(self, text: str) -> str:
        """Answer ``text`` through Hermes, or deterministically as a fallback.

        Never raises: any memory, network, auth or payload failure is handled
        by the deterministic fallback so the bot keeps replying.
        """
        try:
            if not self._bridge.token or not self._bridge.url:
                log.warning("hermes.bridge_unconfigured")
                return await self._fallback(text)
            memory_context = await self._memory_context(text)
            messages = self._build_messages(text, memory_context)
            return await self._call_bridge(messages)
        except Exception as exc:
            log.warning(
                "hermes.smart_reply_fallback",
                error=type(exc).__name__,
            )
            return await self._fallback(text)

    # ── memory + prompt ────────────────────────────────────────────────────
    async def _owner_user_id(self) -> uuid.UUID | None:
        """Resolve the owner's ``users.id`` (explicit override or DB lookup)."""
        if self._owner_id is not None:
            try:
                return uuid.UUID(self._owner_id)
            except ValueError:
                return None
        async with self._deps.session_factory() as session:
            telegram_id = (self._deps.settings.owner_telegram_id or "").strip()
            user_id: uuid.UUID | None = None
            if telegram_id:
                user_id = await session.scalar(
                    select(ChannelIdentity.user_id).where(
                        ChannelIdentity.channel == "telegram",
                        ChannelIdentity.channel_user_id == telegram_id,
                    )
                )
            if user_id is None:
                user_id = await session.scalar(select(User.id).where(User.role == "owner").limit(1))
        return user_id

    async def _memory_context(self, text: str) -> str:
        """Read-only owner-scoped memory hits, crash-proof and empty on failure."""
        db_path = _sqlite_path(self._deps.settings.database_url)
        if db_path is None or not db_path.exists():
            return ""
        try:
            user_id = await self._owner_user_id()
            if user_id is None:
                return ""
            facts = await asyncio.to_thread(search, db_path, text, str(user_id))
        except Exception:
            log.warning("hermes.memory_lookup_failed", exc_info=True)
            return ""
        return render_context(facts)

    def _build_messages(self, text: str, memory_context: str) -> list[dict[str, str]]:
        try:
            from apps.worker.handlers import render_system_prompt

            system = render_system_prompt(self._deps.settings)
        except Exception:
            system = "You are Sahayak, a helpful personal AI assistant."
        if memory_context:
            system += f"\n\n{MEMORY_CONTEXT_HEADER}\n{memory_context}"
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ]

    # ── bridge call ────────────────────────────────────────────────────────
    async def _post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        if self._client is not None:
            return await self._client.post(url, json=json, headers=headers)
        async with httpx.AsyncClient(
            timeout=self._bridge.timeout_seconds, transport=self._transport
        ) as client:
            return await client.post(url, json=json, headers=headers)

    async def _call_bridge(self, messages: list[dict[str, str]]) -> str:
        url = f"{self._bridge.url.rstrip('/')}/chat/completions"
        body: dict[str, Any] = {
            "model": self._bridge.model,
            "messages": messages,
            "max_tokens": self._bridge.max_tokens,
        }
        headers = {"Authorization": f"Bearer {self._bridge.token}"}
        try:
            response = await self._post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise BridgeUnreachable(f"bridge not reachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise BridgeUnreachable(f"bridge returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BridgeUnreachable("bridge returned invalid JSON") from exc
        content = _completion_text(payload)
        if not content:
            raise BridgeUnreachable("bridge returned an empty completion")
        return content

    # ── deterministic fallback ─────────────────────────────────────────────
    async def _fallback(self, text: str) -> str:
        """Existing deterministic pipeline; never raises."""
        try:
            registry = build_default_registry(self._deps.settings.local_timezone)
            local = await deterministic_local_answer(text, registry)
            if local:
                return local
            tool_answer = await deterministic_tool_answer(text, registry)
            if tool_answer:
                return tool_answer
            user_id = await self._owner_user_id()
            if user_id is not None:
                async with self._deps.session_factory() as session:
                    conversation_id = await session.scalar(
                        select(Conversation.id)
                        .where(Conversation.user_id == user_id)
                        .order_by(Conversation.last_message_at.desc().nullslast())
                        .limit(1)
                    )
                    recall = await deterministic_recall_answer(
                        session, user_id, conversation_id, text
                    )
                if recall:
                    return recall
        except Exception:
            log.warning("hermes.fallback_failed", exc_info=True)
        return _OLLAMA_DOWN_NOTICE


def _completion_text(payload: Any) -> str:
    """Extract ``choices[0].message.content`` from an OpenAI-compatible body."""
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    return content.strip() if isinstance(content, str) else ""
