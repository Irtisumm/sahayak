"""Telegram pipeline -> Hermes bridge integration (client side).

``HermesIntegration.smart_reply`` is the single entry point for a message that
needs intelligent processing:

1. a required-choice, small-``max_tokens`` routing call that selects one of the
   three existing Sahayak execution paths: ordinary chat (normal bridge reply),
   lightweight registry tools (``HermesToolRoute`` -> ``chat_with_tools``), or
   Hermes worker work (``HermesTaskRoute``). The canonical classifier contract
   lives in :mod:`apps.task_routing`; an internal compatible fallback keeps the
   pipeline safe when that module is unavailable;
2. read-only memory lookup via :mod:`core.memory_readonly` (owner-scoped);
3. prompt assembly with the memory context injected into the system message;
4. OpenAI-compatible call to the loopback Sahayak Model Bridge
   (``POST {url}/chat/completions`` with ``Authorization: Bearer <token>``),
   which fronts ``qwen3.7-flash`` (``sahayak-qwen37-flash``);
5. fail-open: when the bridge is unreachable, unauthorized, returns a non-200
   or an empty completion, the reply falls back to the EXISTING deterministic
   pipeline (clock / arithmetic / tools / memory recall). A failure here never
   raises and therefore never crashes the bot.

No inference is performed by this module itself; it only speaks HTTP to the
bridge. The bridge owns provider credentials and the request budget.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.engine import make_url

from apps.bridge import (
    _OLLAMA_DOWN_NOTICE,
    deterministic_local_answer,
    deterministic_recall_answer,
    deterministic_tool_answer,
    load_prefs_dict,
)
from apps.memory import key_tokens, retrieve_chunks, tokenize
from apps.memory_v2 import knowledge_block
from core.db.models import ChannelIdentity, Conversation, User
from core.memory.short_term import load_recent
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

ROUTE_CHAT = "chat"
ROUTE_TOOL = "tool"
ROUTE_HERMES_TASK = "hermes_task"

_TASK_TOOL_NAME = "request_hermes_task"
_CHAT_TOOL_NAME = "route_chat"
_ROUTE_MAX_TOKENS = 128
# A clarify decision carries 3-4 full questions with options, so it needs more
# room than the bare route choice but stays a cheap bounded call.
_CLARIFY_MAX_TOKENS = 900
_TASK_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": _TASK_TOOL_NAME,
        "description": (
            "Route work to the Sahayak Hermes worker when the request cannot be "
            "completed in this reply: multi-step research, research with verified/"
            "peer-reviewed sources, comparison or long research, source-backed "
            "findings or reports, delivery of findings, multi-step tool use, "
            "coding/software, websites, PDF/Excel/document/report generation, or "
            "file delivery."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The owner's original task request, unchanged.",
                }
            },
            "required": ["prompt"],
        },
    },
}
_CHAT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": _CHAT_TOOL_NAME,
        "description": (
            "Use route='tool' for a focused request that the existing lightweight "
            "registry tool loop (clock, weather, calculator, one short live web "
            "search) can answer in this reply with retrieved source attribution. "
            "Use route='chat' only for ordinary conversation or a simple answer that "
            "needs no external evidence, retrieval, current information, or "
            "deliverable. Never use route='chat' for research, verified-source, "
            "comparison, current-information, or source-backed requests."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "route": {
                    "type": "string",
                    "enum": ["chat", "tool"],
                    "description": (
                        "'chat' for ordinary conversation, 'tool' for a focused "
                        "lightweight registry-tool lookup."
                    ),
                }
            },
        },
    },
}
_ROUTE_TOOLS = [_TASK_TOOL_SCHEMA, _CHAT_TOOL_SCHEMA]
_ROUTE_SYSTEM = (
    "Classify one Sahayak owner message (Bengali, English or Banglish), including "
    "implied actions and contextual follow-ups. Call exactly one tool. "
    "Prefer request_hermes_task for multi-step research, research with verified "
    "sources, comparison or long research, source-backed reports, delivery of "
    "findings, multi-step tool use, coding/software, or creating/sending a file, "
    "artifact, report, PDF, spreadsheet, or website — verified sources, delivered "
    "findings, or an artifact require the Hermes worker. Use route_chat with "
    "route='tool' when one lightweight registry tool (clock, weather, calculator, "
    "or one short live web search) can answer in this reply with source "
    "attribution. Use route='chat' only for ordinary conversation or questions "
    "answerable directly without external evidence or retrieval; never choose "
    "route='chat' for research, current-information, comparison, or source-backed "
    "requests. Research replies must use real source retrieval and cite actual "
    "source URLs."
)


@dataclass(frozen=True, slots=True)
class HermesTaskRoute:
    """Model-selected route to the existing Hermes agent-task pipeline."""

    prompt: str
    selection_id: str | None = None


@dataclass(frozen=True, slots=True)
class HermesToolRoute:
    """Model-selected route to the existing lightweight registry tool loop."""

    prompt: str


@dataclass(frozen=True, slots=True)
class _FallbackRouteDecision:
    """Structural fallback for ``apps.task_routing.TaskRouteDecision``."""

    route: str
    reason: str = "fallback"
    confidence: float = 0.0


_TASK_ROUTING_UNSET = object()
_task_routing_cache: Any = _TASK_ROUTING_UNSET


def _task_routing() -> Any:
    """Lazily import ``apps.task_routing``; ``None`` when unavailable."""
    global _task_routing_cache
    if _task_routing_cache is _TASK_ROUTING_UNSET:
        module: Any
        try:
            from apps import task_routing as module
        except Exception:
            module = None
        _task_routing_cache = module
    return _task_routing_cache


@runtime_checkable
class _ProviderSelectionResolver(Protocol):
    async def load_active_selection(self) -> str | None: ...

    async def select_active(self, provider_id: str) -> Any | None: ...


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
        """Build the safest available loopback bridge client configuration.

        The supervisor deliberately scrubs ``SAHAYAK_BRIDGE_TOKEN`` from the app
        child and injects the same scoped bridge credential as
        ``LLM_CLOUD_API_KEY`` with ``LLM_CLOUD_BASE_URL`` pointing at loopback.
        Accept that supervisor-managed loopback pairing as a fallback; never
        promote a remote/provider cloud endpoint or key into this client.
        """
        token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
        url = os.environ.get("SAHAYAK_BRIDGE_URL", "").strip()
        if not token:
            loopback = _loopback_cloud_bridge_config()
            if loopback is not None:
                token, url = loopback
        return cls(
            token=token,
            url=url or DEFAULT_BRIDGE_URL,
            model=os.environ.get("SAHAYAK_BRIDGE_MODEL", DEFAULT_BRIDGE_MODEL).strip()
            or DEFAULT_BRIDGE_MODEL,
        )


def _loopback_cloud_bridge_config() -> tuple[str, str] | None:
    """Return loopback ``LLM_CLOUD_*`` credentials only when supervisor-managed.

    A remote provider endpoint (for example Token Harbor) is deliberately
    rejected: this client must authenticate to the local budgeted bridge, never
    to an upstream provider.
    """
    token = os.environ.get("LLM_CLOUD_API_KEY", "").strip()
    raw_url = os.environ.get("LLM_CLOUD_BASE_URL", "").strip()
    if not token or not raw_url:
        return None
    try:
        split = urlsplit(raw_url)
    except ValueError:
        return None
    host = (split.hostname or "").strip().lower().rstrip(".")
    if split.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    if (split.path or "").rstrip("/") != "/v1":
        return None
    if split.username or split.password or split.query or split.fragment:
        return None
    port = split.port
    if port is not None and not 1 <= port <= 65535:
        return None
    normalized = str(raw_url).rstrip("/")
    if not normalized.endswith("/v1"):
        return None
    return token, normalized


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
        enable_task_classifier: bool = True,
    ) -> None:
        self._deps = deps
        self._bridge = bridge if bridge is not None else HermesBridgeConfig.from_env()
        self._transport = transport
        self._client = client
        self._owner_id = owner_id
        self._enable_task_classifier = enable_task_classifier

    @property
    def bridge_config(self) -> HermesBridgeConfig:
        return self._bridge

    # ── public entry point ─────────────────────────────────────────────────
    async def smart_reply(self, text: str) -> str | HermesTaskRoute | HermesToolRoute:
        """Answer ``text`` through Hermes, or deterministically as a fallback.

        Returns ``HermesTaskRoute`` when the model selects the existing Hermes
        agent-task pipeline, ``HermesToolRoute`` when it selects the existing
        lightweight registry tool loop, and ``str`` for ordinary chat replies.
        Never raises: any memory, network, auth or payload failure is handled by
        the deterministic fallback so the bot keeps replying.
        """
        try:
            if not self._bridge.token or not self._bridge.url:
                log.warning("hermes.bridge_unconfigured")
                return await self._fallback(text)
            route: str | None = None
            selection_id = await self._current_selection_id()
            if self._enable_task_classifier:
                route_context = await self._routing_context_text(text)
                route = await self._classify_route(text, route_context, selection_id)
                if route == ROUTE_HERMES_TASK:
                    return HermesTaskRoute(prompt=text, selection_id=selection_id)
                if route == ROUTE_TOOL:
                    return HermesToolRoute(prompt=text)
            memory_context = await self._memory_context(text)
            messages = self._build_messages(text, memory_context)
            # Routing is decided once (2026-12-22). A `chat` classification means
            # the owner's request is conversational — the reply pass no longer
            # offers the request_hermes_task tool, so a conversational request
            # (production incident 2026-12-21: "আমার জন্য একটা মুভি সাজেক্ট করো
            # তো") can no longer be escalated into a Sandbox worker task. Two
            # exceptions keep genuine escalation: the owner text itself
            # referencing external execution/delivery (defence-in-depth gate
            # below), and the legacy path with the classifier disabled.
            return await self._call_bridge(
                messages,
                text,
                include_task_tool=route != ROUTE_CHAT or _escalation_gate(text),
                selection_id=selection_id,
            )
        except Exception as exc:
            log.warning(
                "hermes.smart_reply_fallback",
                error=type(exc).__name__,
            )
            return await self._fallback(text)

    # ── task routing ───────────────────────────────────────────────────────
    async def _routing_context_text(self, text: str) -> str:
        """Bounded owner-scoped context for follow-up routing; never raises."""
        try:
            from apps import task_routing_context

            builder = getattr(task_routing_context, "build_routing_context", None)
            if not callable(builder):
                return ""
            context = await builder(self._deps, text)
            rendered = getattr(context, "rendered", None)
            return rendered.strip() if isinstance(rendered, str) else ""
        except Exception:
            log.warning("hermes.routing_context_failed", exc_info=True)
            return ""

    async def _classify_route(
        self, text: str, context: str = "", selection_id: str | None = None
    ) -> str:
        """Model-classify one message into chat, lightweight tool, or Hermes work.

        A required tool choice with a small ``max_tokens`` cap makes routing
        explicit and cheap before normal inference. Any failure returns
        ``ROUTE_CHAT`` so the normal reply path still runs.
        """
        try:
            url = f"{self._bridge.url.rstrip('/')}/chat/completions"
            system_prompt = _routing_system_prompt(context)
            # Gap doc §2.2: the classifier must see truthful capability
            # availability. Appended AFTER _routing_system_prompt so the
            # bounded RoutingContext text is not truncated by
            # task_routing.MAX_CONTEXT_CHARS; fail-open like the reply path.
            try:
                from apps.capability_context import render_capability_context

                capability_context = render_capability_context("bn")
                if capability_context:
                    system_prompt = f"{system_prompt}\n\n{capability_context}"
            except Exception:
                log.warning("hermes.capability_context_failed", exc_info=True)
            body = {
                "model": self._bridge.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": text},
                ],
                "max_tokens": _ROUTE_MAX_TOKENS,
                "tools": _routing_tools(),
                "tool_choice": "required",
            }
            response = await self._post_with_selection(
                url,
                json=body,
                headers={"Authorization": f"Bearer {self._bridge.token}"},
                selection_id=selection_id,
            )
            if response.status_code != 200:
                log.info(
                    "hermes.route_decision",
                    route=ROUTE_CHAT,
                    confidence_bucket="unknown",
                    reason_chars=0,
                    context_present=bool(context.strip()),
                )
                return ROUTE_CHAT
            payload = response.json()
            classification = _classify_payload(payload)
            log.info(
                "hermes.route_decision",
                route=classification.route,
                confidence_bucket=_confidence_bucket(classification.confidence),
                reason_chars=classification.reason_chars,
                context_present=bool(context.strip()),
            )
            return classification.route
        except Exception:
            log.warning("hermes.route_classify_failed", error="classification_error")
            return ROUTE_CHAT

    async def clarify_questions(self, text: str, context: str = "") -> tuple[str, ...]:
        """Decide whether the owner must be asked questions before task execution.

        One bounded required-choice call through the same bridge, using
        ``apps.task_clarify`` (pure schema/prompt/parsing). Honours an
        explicit ask-first instruction and detects genuinely missing
        essential parameters while skipping what the owner context already
        answers. Fail-open: any error returns ``()`` so execution proceeds as
        before — the post-run awaiting-input net still catches a worker that
        asks questions instead of producing deliverables.
        """
        try:
            from apps import task_clarify

            url = f"{self._bridge.url.rstrip('/')}/chat/completions"
            body = {
                "model": self._bridge.model,
                "messages": [
                    {"role": "system", "content": task_clarify.clarify_system_prompt(context)},
                    {"role": "user", "content": text},
                ],
                "max_tokens": _CLARIFY_MAX_TOKENS,
                "tools": task_clarify.clarify_tools(),
                "tool_choice": "required",
            }
            selection_id = await self._current_selection_id()
            response = await self._post_with_selection(
                url,
                json=body,
                headers={"Authorization": f"Bearer {self._bridge.token}"},
                selection_id=selection_id,
            )
            if response.status_code != 200:
                log.info(
                    "hermes.clarify_decision",
                    ask=False,
                    questions=0,
                    context_present=bool(context.strip()),
                    http_status=response.status_code,
                )
                return ()
            decision = task_clarify.parse_clarify_decision(response.json())
            log.info(
                "hermes.clarify_decision",
                ask=decision.ask,
                questions=len(decision.questions),
                context_present=bool(context.strip()),
            )
            return decision.questions
        except Exception:
            log.warning("hermes.clarify_failed", error="clarification_error")
            return ()

    async def routing_context_text(self, text: str) -> str:
        """Public bounded owner-scoped context (memory + recent conversation)."""
        return await self._routing_context_text(text)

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
        """Owner-scoped, relevance-filtered memory/profile/history context."""
        try:
            user_id = await self._owner_user_id()
            if user_id is None:
                return ""
            query_tokens = set(tokenize(text))
            async with self._deps.session_factory() as session:
                conversation_id = await session.scalar(
                    select(Conversation.id)
                    .where(Conversation.user_id == user_id)
                    .order_by(Conversation.last_message_at.desc().nullslast())
                    .limit(1)
                )
                prefs = await load_prefs_dict(session, user_id)
                recent = await load_recent(
                    session,
                    conversation_id,
                    limit=int(getattr(self._deps.settings, "memory_context_messages", 10) or 10),
                )
                chunks = await retrieve_chunks(session, user_id, text, limit=3)
                knowledge = await knowledge_block(session, user_id, text, limit=4)

            parts: list[str] = []
            profile_lines = [
                f"{key} = {value}"
                for key, value in prefs.items()
                if query_tokens & (key_tokens(key) | key_tokens(value))
            ]
            if profile_lines:
                parts.append("[User Profile]\n" + "\n".join(profile_lines))
            if chunks:
                parts.append("[Relevant Past Memory]\n" + "\n".join(chunks))
            relevant_recent = [
                f"[{'User' if item['role'] == 'user' else 'Bot'}]: {item['content']}"
                for item in recent
                if query_tokens & key_tokens(item["content"])
            ]
            if relevant_recent:
                parts.append("[Recent Conversation]\n" + "\n".join(relevant_recent))
            if knowledge:
                parts.append(knowledge)
            context = "\n\n".join(parts)
            return f"{MEMORY_CONTEXT_HEADER}\n{context}" if context else ""
        except Exception:
            log.warning("hermes.memory_lookup_failed", exc_info=True)
        # Read-only fallback preserves the old direct fact lookup if the richer
        # async context path is unavailable.
        try:
            db_path = _sqlite_path(self._deps.settings.database_url)
            if db_path is None or not db_path.exists():
                return ""
            user_id = await self._owner_user_id()
            if user_id is None:
                return ""
            facts = await asyncio.to_thread(search, db_path, text, str(user_id))
            rendered = render_context(facts)
            return f"{MEMORY_CONTEXT_HEADER}\n{rendered}" if rendered else ""
        except Exception:
            log.warning("hermes.memory_lookup_failed", exc_info=True)
            return ""

    def _build_messages(self, text: str, memory_context: str) -> list[dict[str, str]]:
        try:
            from apps.worker.handlers import render_system_prompt

            system = render_system_prompt(self._deps.settings)
        except Exception:
            system = "You are Sahayak, a helpful personal AI assistant."
        system += (
            "\n\nTASK ROUTING: In this reply you cannot execute tools yourself. "
            "Answer ordinary conversation directly: recommendations, suggestions, "
            "explanations, opinions, and general-knowledge questions never require "
            "task routing. Only when the owner asks for real research with verified "
            "sources, multi-step tool use, coding/software, or creating/sending a "
            "file/artifact/report would task routing be appropriate — and in this "
            "reply that routing decision has already been made upstream, so answer "
            "the request directly."
        )
        system += (
            "\n\nSOURCE ATTRIBUTION: For research, current-information, or "
            "evidence requests, rely only on real retrieved sources and cite the "
            "actual source URLs in the reply. Never answer research from memory or "
            "invent sources; if retrieval fails, say honestly that no verified "
            "source was found."
        )
        try:
            from apps.capability_context import render_capability_context

            capability_context = render_capability_context("bn")
            if capability_context:
                system += "\n\n" + capability_context
        except Exception:
            log.warning("hermes.capability_context_failed", exc_info=True)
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

    async def _current_selection_id(self) -> str | None:
        """Snapshot the current active provider selection for one smart reply."""
        explicit_provider_id = getattr(self._deps, "provider_selection_id", None)
        if explicit_provider_id is not None:
            if not isinstance(explicit_provider_id, str) or not explicit_provider_id.strip():
                raise BridgeUnreachable("active provider selection is invalid")
            resolver = getattr(self._deps, "provider_selector", None)
            if not isinstance(resolver, _ProviderSelectionResolver):
                raise BridgeUnreachable("provider selection resolver is unavailable")
            try:
                provider = await resolver.select_active(explicit_provider_id.strip())
            except Exception:
                log.warning("hermes.provider_selection_failed", exc_info=True)
                raise BridgeUnreachable("provider selection could not be resolved") from None
            if provider is None:
                raise BridgeUnreachable("active provider selection is unavailable")
            return explicit_provider_id.strip()

        resolver = getattr(self._deps, "provider_selector", None)
        if not isinstance(resolver, _ProviderSelectionResolver):
            return None
        try:
            selection_id = await resolver.load_active_selection()
        except Exception:
            log.warning("hermes.provider_selection_failed", exc_info=True)
            raise BridgeUnreachable("provider selection could not be resolved") from None
        if selection_id is None:
            return None
        try:
            provider = await resolver.select_active(selection_id)
        except Exception:
            log.warning("hermes.provider_selection_failed", exc_info=True)
            raise BridgeUnreachable("provider selection could not be resolved") from None
        if provider is None:
            raise BridgeUnreachable("active provider selection is unavailable")
        return selection_id

    async def _post_with_selection(
        self,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str],
        selection_id: str | None,
        fail_on_missing: bool = False,
    ) -> httpx.Response:
        if fail_on_missing and selection_id is None:
            raise BridgeUnreachable("active provider selection is unavailable")
        if selection_id is not None:
            json = {**json, "selection_id": selection_id}
        return await self._post(url, json=json, headers=headers)

    async def _call_bridge(
        self,
        messages: list[dict[str, str]],
        user_text: str,
        *,
        include_task_tool: bool = True,
        selection_id: str | None = None,
    ) -> str | HermesTaskRoute:
        url = f"{self._bridge.url.rstrip('/')}/chat/completions"
        body: dict[str, Any] = {
            "model": self._bridge.model,
            "messages": messages,
            "max_tokens": self._bridge.max_tokens,
        }
        if include_task_tool:
            body["tools"] = [_TASK_TOOL_SCHEMA]
            body["tool_choice"] = "auto"
        headers = {"Authorization": f"Bearer {self._bridge.token}"}
        try:
            response = await self._post_with_selection(
                url,
                json=body,
                headers=headers,
                selection_id=selection_id,
            )
        except httpx.HTTPError as exc:
            raise BridgeUnreachable(f"bridge not reachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise BridgeUnreachable(f"bridge returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BridgeUnreachable("bridge returned invalid JSON") from exc
        # The task tool is only offered when the routing classifier decided the
        # message needs Hermes work; without it, a stray tool_calls payload must
        # never escalate (single routing decision, see smart_reply).
        if include_task_tool and _requests_task(payload):
            return HermesTaskRoute(prompt=user_text, selection_id=selection_id)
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


_ROUTE_ALIASES: dict[str, str] = {
    "chat": ROUTE_CHAT,
    "route_chat": ROUTE_CHAT,
    "conversation": ROUTE_CHAT,
    "direct": ROUTE_CHAT,
    "reply": ROUTE_CHAT,
    "tool": ROUTE_TOOL,
    "tools": ROUTE_TOOL,
    "route_tool": ROUTE_TOOL,
    "registry_tool": ROUTE_TOOL,
    "chat_with_tools": ROUTE_TOOL,
    "hermes_task": ROUTE_HERMES_TASK,
    "route_hermes_task": ROUTE_HERMES_TASK,
    "request_hermes_task": ROUTE_HERMES_TASK,
    "hermes": ROUTE_HERMES_TASK,
    "task": ROUTE_HERMES_TASK,
    "worker": ROUTE_HERMES_TASK,
}


def _canonical_route(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _ROUTE_ALIASES.get(value.strip().casefold())


def _routing_tools() -> list[dict[str, Any]]:
    """Classifier tool schemas from ``apps.task_routing`` with safe fallback."""
    module = _task_routing()
    if module is not None:
        fn = getattr(module, "routing_tools", None)
        if callable(fn):
            try:
                tools = fn()
            except Exception:
                log.warning("hermes.routing_tools_failed", exc_info=True)
            else:
                if isinstance(tools, (list, tuple)) and tools:
                    return list(tools)
    return _ROUTE_TOOLS


def _routing_system_prompt(context: str = "") -> str:
    """Classifier prompt from ``apps.task_routing`` with safe fallback."""
    module = _task_routing()
    if module is not None:
        fn = getattr(module, "routing_system_prompt", None)
        if callable(fn):
            prompt: Any = None
            try:
                prompt = fn(context)
            except TypeError:
                try:
                    prompt = fn()
                except Exception:
                    log.warning("hermes.routing_prompt_failed", exc_info=True)
            except Exception:
                log.warning("hermes.routing_prompt_failed", exc_info=True)
            if isinstance(prompt, str) and prompt.strip():
                return prompt
    return _ROUTE_SYSTEM


def _validate_decision(module: Any, decision: Any) -> Any | None:
    """Run the canonical validator defensively; ``None`` means rejected."""
    fn = getattr(module, "validate_decision", None)
    if not callable(fn):
        return decision
    try:
        result = fn(decision)
    except Exception:
        log.warning("hermes.route_validation_failed", exc_info=True)
        return None
    if result is False:
        return None
    if result is None or result is True:
        return decision
    return result


def _make_route_decision(module: Any, fallback: _FallbackRouteDecision) -> Any:
    cls = getattr(module, "TaskRouteDecision", None)
    if isinstance(cls, type):
        try:
            return cls(
                route=fallback.route,
                reason=fallback.reason,
                confidence=fallback.confidence,
            )
        except Exception:
            try:
                return cls(fallback.route, fallback.reason, fallback.confidence)
            except Exception:
                pass
    return fallback


def _decision_route(decision: Any) -> str | None:
    if isinstance(decision, str):
        return _canonical_route(decision)
    if isinstance(decision, dict):
        return _canonical_route(decision.get("route"))
    return _canonical_route(getattr(decision, "route", None))


@dataclass(frozen=True, slots=True)
class _Classification:
    """Internal classifier result plus safe-to-log diagnostics metadata."""

    route: str
    confidence: float | None = None
    reason_chars: int = 0


def _safe_confidence(decision: Any) -> float | None:
    value = getattr(decision, "confidence", None)
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _safe_reason_chars(decision: Any) -> int:
    reason = getattr(decision, "reason", "")
    return len(reason) if isinstance(reason, str) else 0


def _confidence_bucket(confidence: float | None) -> str:
    """Coarse confidence bucket for diagnostics; never logs model output."""
    if confidence is None or confidence != confidence:
        return "unknown"
    if confidence >= 0.8:
        return "high"
    if confidence >= 0.5:
        return "medium"
    return "low"


def _classify_payload(payload: Any) -> _Classification:
    """Map an OpenAI-compatible classifier response to route + safe metadata."""
    module = _task_routing()
    if module is not None:
        parse_fn = getattr(module, "parse_route_decision", None)
        if callable(parse_fn):
            raw: Any = None
            try:
                raw = parse_fn(payload)
            except Exception:
                log.warning("hermes.route_parse_failed", exc_info=True)
            if raw is not None:
                validated = _validate_decision(module, raw)
                route = _decision_route(validated)
                if route is not None:
                    meta = validated if validated is not None else raw
                    return _Classification(route, _safe_confidence(meta), _safe_reason_chars(meta))
    fallback = _fallback_parse_route_decision(payload)
    if module is not None:
        candidate = _make_route_decision(module, fallback)
        validated = _validate_decision(module, candidate)
        route = _decision_route(validated)
        meta = validated if validated is not None else candidate
        return _Classification(
            route if route is not None else ROUTE_CHAT,
            _safe_confidence(meta),
            _safe_reason_chars(meta),
        )
    return _Classification(fallback.route, fallback.confidence, len(fallback.reason or ""))


def _route_from_payload(payload: Any) -> str:
    """Map an OpenAI-compatible classifier response to a canonical route."""
    return _classify_payload(payload).route


def _coerce_arguments(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _route_from_tool_choice(name: Any, arguments: Any) -> str | None:
    name_route = _canonical_route(name)
    args = _coerce_arguments(arguments)
    arg_route: str | None = None
    for key in ("route", "mode", "kind", "path", "target"):
        if key in args:
            arg_route = _canonical_route(args.get(key))
            if arg_route is not None:
                break
    if name_route == ROUTE_HERMES_TASK:
        return ROUTE_HERMES_TASK
    if name_route == ROUTE_TOOL:
        return ROUTE_TOOL
    if arg_route in {ROUTE_TOOL, ROUTE_HERMES_TASK}:
        return arg_route
    if name_route == ROUTE_CHAT:
        return ROUTE_CHAT
    if arg_route == ROUTE_CHAT:
        return ROUTE_CHAT
    return None


def _route_from_function(function: Any) -> str | None:
    if not isinstance(function, dict):
        return None
    return _route_from_tool_choice(function.get("name"), function.get("arguments"))


def _route_from_json_object(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    route = _canonical_route(obj.get("route") or obj.get("mode") or obj.get("kind"))
    if route in {ROUTE_TOOL, ROUTE_HERMES_TASK}:
        return route
    tool_value = obj.get("tool") or obj.get("name") or obj.get("function")
    if isinstance(tool_value, dict):
        tool_value = tool_value.get("name")
    tool_route = _canonical_route(tool_value)
    arguments = _coerce_arguments(obj.get("arguments") or obj.get("args") or obj.get("parameters"))
    arg_route = _canonical_route(arguments.get("route"))
    if tool_route == ROUTE_HERMES_TASK:
        return ROUTE_HERMES_TASK
    if tool_route == ROUTE_TOOL:
        return ROUTE_TOOL
    if arg_route in {ROUTE_TOOL, ROUTE_HERMES_TASK}:
        return arg_route
    if tool_route == ROUTE_CHAT:
        return ROUTE_CHAT
    if route == ROUTE_CHAT:
        return ROUTE_CHAT
    return None


def _json_objects_in_text(content: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    for index, char in enumerate(content):
        if char != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(content[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
    return objects


def _route_from_content(content: Any) -> str | None:
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text:
        return None
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1 :]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    for obj in _json_objects_in_text(text):
        route = _route_from_json_object(obj)
        if route is not None:
            return route
    return None


def _fallback_parse_route_decision(payload: Any) -> _FallbackRouteDecision:
    """Parse native tool calls or content JSON without ``apps.task_routing``."""
    if not isinstance(payload, dict):
        return _FallbackRouteDecision(ROUTE_CHAT, "invalid_payload", 0.0)
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return _FallbackRouteDecision(ROUTE_CHAT, "missing_choice", 0.0)
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return _FallbackRouteDecision(ROUTE_CHAT, "missing_message", 0.0)
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else call
            route = _route_from_function(function)
            if route is not None:
                return _FallbackRouteDecision(route, "tool_call", 0.9)
    legacy = message.get("function_call")
    if isinstance(legacy, dict):
        route = _route_from_function(legacy)
        if route is not None:
            return _FallbackRouteDecision(route, "function_call", 0.9)
    content_route = _route_from_content(message.get("content"))
    if content_route is not None:
        return _FallbackRouteDecision(content_route, "content", 0.7)
    return _FallbackRouteDecision(ROUTE_CHAT, "default", 0.0)


def _selected_route(payload: Any) -> str:
    """Extract the classifier's tool choice; default to direct chat."""
    if not isinstance(payload, dict):
        return _CHAT_TOOL_NAME
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return _CHAT_TOOL_NAME
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return _CHAT_TOOL_NAME
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                continue
            function = call.get("function")
            if isinstance(function, dict):
                name = function.get("name")
                if name in {_TASK_TOOL_NAME, _CHAT_TOOL_NAME}:
                    return str(name)
    content = message.get("content")
    if isinstance(content, str):
        lowered = content.casefold()
        if _TASK_TOOL_NAME in lowered:
            return _TASK_TOOL_NAME
        if _CHAT_TOOL_NAME in lowered:
            return _CHAT_TOOL_NAME
    return _CHAT_TOOL_NAME


def _escalation_gate(text: str) -> bool:
    """Defence-in-depth gate for reply-pass task escalation (2026-12-22).

    The reply model may still escalate to the Hermes worker when the owner text
    itself references external execution or delivery — that keeps genuine
    research/code/file requests escalating even when the small routing
    classifier misroutes them. Conversational texts (recommendations,
    suggestions, explanations, ordinary knowledge) never match these hints, so
    a stray tool call can no longer turn them into worker tasks (production
    incident 2026-12-21: "আমার জন্য একটা মুভি সাজেক্ট করো তো").
    """
    lowered = (text or "").casefold()
    if not lowered:
        return False
    for hint in _ESCALATION_HINTS:
        if hint.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(hint)}(?![a-z0-9])", lowered):
                return True
        elif hint in lowered:
            return True
    return False


_ESCALATION_HINTS: tuple[str, ...] = (
    # research / verified sources
    "research",
    "verified",
    "sources",
    "source",
    "compare",
    "findings",
    # delivery / artifacts
    "send me",
    "deliver",
    "report",
    "pdf",
    "excel",
    "spreadsheet",
    "file",
    "document",
    "website",
    "zip",
    # software work
    "code",
    "software",
    "build",
    "implement",
    "deploy",
    # Bengali (distinctive multi-character words; substring match is safe)
    "গবেষণা",
    "তুলনা",
    "সূত্র",
    "যাচাই",
    "রিপোর্ট",
    "পিডিএফ",
    "এক্সেল",
    "স্প্রেডশিট",
    "ফাইল",
    "ডকুমেন্ট",
    "কোড",
    "ওয়েবসাইট",
    "বানাও",
    "তৈরি",
    "পাঠাও",
    "পাঠিয়ে",
    "ডেলিভারি",
)


def _requests_task(payload: Any) -> bool:
    """Whether the OpenAI-compatible response selects the Hermes task tool.

    Some tool-capable models emit the Sahayak task protocol as a plain JSON
    object instead of native ``tool_calls``; both shapes are accepted so the
    existing Hermes worker remains the single execution path.
    """
    if not isinstance(payload, dict):
        return False
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return False
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                continue
            function = call.get("function")
            if isinstance(function, dict) and function.get("name") == _TASK_TOOL_NAME:
                return True
    return _content_requests_task(message.get("content"))


def _content_requests_task(content: Any) -> bool:
    """Recognize a task-routing JSON object emitted as ordinary content."""
    if not isinstance(content, str):
        return False
    text = content.strip()
    if not text or "{" not in text or "}" not in text:
        return False
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1 :]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return False
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed.get("tool") == _TASK_TOOL_NAME
