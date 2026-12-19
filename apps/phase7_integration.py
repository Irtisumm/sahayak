"""Phase 7A thin Hermes/context integration adapter.

This module is the lead-owned wiring point between the existing three-route
classifier (:mod:`apps.task_routing`), the truthful capability list
(:mod:`apps.capability_context`), durable task records and the new Phase 7A
pipelines.

It is deliberately thin and side-effect free at import time:

* :func:`map_route` refines an existing routing decision into one of
  ``chat``, ``tool``, ``hermes_task``, ``research``, ``coding`` or ``control``
  using an explicit semantic intent and configured capability availability.
  When the integration is disabled, existing ``chat``/``tool``/``hermes_task``
  decisions are preserved unchanged.
* :func:`build_context_block` composes a bounded owner/project/task context
  block from owner-scoped routing context, durable task status and the truthful
  capability context. It never leaks another owner's task and never raises.
* :class:`ResearchHandler` and :class:`CodingHandler` are structural protocols
  the lead can satisfy with wrappers around ``apps.research_pipeline`` and
  ``apps.coding_pipeline``. Those modules are never imported at module load;
  handlers are injected explicitly or resolved lazily with :func:`load_handler`.
* Browser actions are refused when no contained browser driver is configured;
  external effects without an owner approval identifier are refused via
  :class:`apps.browser_contract.ApprovalRequired`.

No network calls, database writes, filesystem changes or background tasks run
here. This module does not edit or replace existing chat/tool behavior.
"""

from __future__ import annotations

import importlib
import inspect
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from apps.browser_contract import (
    ApprovalRequired,
    BrowserRequest,
    prepare_action,
)
from apps.capability_context import (
    CAPABILITY_CONTEXT_HEADER,
    CAPABILITY_CONTEXT_HEADER_BN,
    Capability,
    build_capability_context,
    normalize_language,
)
from apps.task_routing import (
    ROUTE_CHAT,
    ROUTE_HERMES_TASK,
    ROUTE_TOOL,
)

ROUTE_RESEARCH = "research"
ROUTE_CODING = "coding"
ROUTE_CONTROL = "control"

INTEGRATION_ROUTES = (
    ROUTE_CHAT,
    ROUTE_TOOL,
    ROUTE_HERMES_TASK,
    ROUTE_RESEARCH,
    ROUTE_CODING,
    ROUTE_CONTROL,
)

DEFAULT_CONTEXT_CHARS = 1200
MIN_OWNER_CONTEXT_BUDGET = 40

_EXISTING_ROUTES = frozenset({ROUTE_CHAT, ROUTE_TOOL, ROUTE_HERMES_TASK})
_EXTENDED_ROUTES = frozenset({ROUTE_RESEARCH, ROUTE_CODING, ROUTE_CONTROL})
# Internal marker: browser actions are not a routed task type and are refused
# when no contained driver exists.
_BROWSER_INTENT = "browser"

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SPACE_RE = re.compile(r"\s+")

_ROUTE_ALIASES: dict[str, str] = {
    # Existing routes.
    "chat": ROUTE_CHAT,
    "route_chat": ROUTE_CHAT,
    "conversation": ROUTE_CHAT,
    "direct": ROUTE_CHAT,
    "direct_chat": ROUTE_CHAT,
    "reply": ROUTE_CHAT,
    "chat_reply": ROUTE_CHAT,
    "tool": ROUTE_TOOL,
    "tools": ROUTE_TOOL,
    "route_tool": ROUTE_TOOL,
    "registry_tool": ROUTE_TOOL,
    "lightweight_tool": ROUTE_TOOL,
    "chat_with_tools": ROUTE_TOOL,
    "hermes_task": ROUTE_HERMES_TASK,
    "route_hermes_task": ROUTE_HERMES_TASK,
    "request_hermes_task": ROUTE_HERMES_TASK,
    "hermes": ROUTE_HERMES_TASK,
    "hermes_worker": ROUTE_HERMES_TASK,
    "agent_task": ROUTE_HERMES_TASK,
    "worker_task": ROUTE_HERMES_TASK,
    "worker": ROUTE_HERMES_TASK,
    "task": ROUTE_HERMES_TASK,
    # Extended routes.
    "research": ROUTE_RESEARCH,
    "route_research": ROUTE_RESEARCH,
    "web_research": ROUTE_RESEARCH,
    "deep_research": ROUTE_RESEARCH,
    "research_task": ROUTE_RESEARCH,
    "research_report": ROUTE_RESEARCH,
    "source_research": ROUTE_RESEARCH,
    "investigate": ROUTE_RESEARCH,
    "investigation": ROUTE_RESEARCH,
    "coding": ROUTE_CODING,
    "code": ROUTE_CODING,
    "route_coding": ROUTE_CODING,
    "coding_task": ROUTE_CODING,
    "code_task": ROUTE_CODING,
    "software": ROUTE_CODING,
    "website": ROUTE_CODING,
    "web_development": ROUTE_CODING,
    "development": ROUTE_CODING,
    "project": ROUTE_CODING,
    "project_edit": ROUTE_CODING,
    "build_website": ROUTE_CODING,
    "control": ROUTE_CONTROL,
    "route_control": ROUTE_CONTROL,
    "task_control": ROUTE_CONTROL,
    "control_task": ROUTE_CONTROL,
    "status": ROUTE_CONTROL,
    "task_status": ROUTE_CONTROL,
    "cancel": ROUTE_CONTROL,
    "task_cancel": ROUTE_CONTROL,
    "pause": ROUTE_CONTROL,
    "resume": ROUTE_CONTROL,
    "task_pause": ROUTE_CONTROL,
    "task_resume": ROUTE_CONTROL,
    # Browser actions are an explicitly unsupported route until a driver exists.
    "browser": _BROWSER_INTENT,
    "browser_action": _BROWSER_INTENT,
    "browser_automation": _BROWSER_INTENT,
    "computer_use": _BROWSER_INTENT,
    "web_browser": _BROWSER_INTENT,
}

_CAPABILITY_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "header": CAPABILITY_CONTEXT_HEADER,
        "available": "available",
        "unavailable": "unavailable",
        "rule": (
            "rule: describe only these capabilities; never claim an unavailable one."
        ),
    },
    "bn": {
        "header": CAPABILITY_CONTEXT_HEADER_BN,
        "available": "এখন উপলব্ধ",
        "unavailable": "উপলব্ধ নয়",
        "rule": "নিয়ম: শুধু এই সক্ষমতাগুলোই জানাও; অনুপলব্ধ কিছু দাবি করো না।",
    },
}


class BrowserDriverUnavailable(RuntimeError):
    """Raised when a browser action is requested without a contained driver."""


@dataclass(frozen=True, slots=True)
class CapabilityAvailability:
    """Runtime availability used when refining an extended route."""

    research: bool = False
    coding: bool = False
    control: bool = True
    browser: bool = False
    hermes_task: bool = True


@dataclass(frozen=True, slots=True)
class IntegrationRoute:
    """Result of mapping a semantic request onto an integration route."""

    route: str
    reason: str
    source_route: str
    enabled: bool = True
    degraded: bool = False
    handler_available: bool = True
    browser_available: bool = False


@dataclass(frozen=True, slots=True)
class SemanticRequest:
    """Semantic request/decision handed to the integration adapter."""

    text: str = ""
    decision: Any = None
    intent: str | None = None
    project_id: str | None = None
    task_id: str | None = None
    owner_id: str | None = None
    chat_id: str | None = None
    external_effect: bool = False
    approval_id: str | None = None


@dataclass(frozen=True, slots=True)
class HandlerRequest:
    """Bounded input passed to a wired research/coding pipeline handler."""

    text: str
    route: str
    task_id: str | None = None
    project_id: str | None = None
    owner_id: str | None = None
    chat_id: str | None = None
    context: str = ""
    approval_id: str | None = None


@dataclass(frozen=True, slots=True)
class HandlerResult:
    """Normalized handler outcome; partial work is never reported as success."""

    status: str
    route: str = ""
    summary: str = ""
    partial: bool = False
    artifacts: tuple[dict[str, Any], ...] = ()
    data: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class ResearchHandler(Protocol):
    """Protocol for a lazily-wired research pipeline handler."""

    async def __call__(self, request: HandlerRequest) -> HandlerResult: ...


@runtime_checkable
class CodingHandler(Protocol):
    """Protocol for a lazily-wired coding pipeline handler."""

    async def __call__(self, request: HandlerRequest) -> HandlerResult: ...


@dataclass(frozen=True, slots=True)
class ContextBlock:
    """Bounded owner/project/task/capability context rendered for a prompt."""

    rendered: str
    project_id: str | None = None
    task_id: str | None = None
    task_status: str = "none"
    task_partial: bool = False
    task_cancel_requested: bool = False
    owner_context: str = ""
    capabilities: str = ""
    truncated: bool = False
    browser_available: bool = False


def _canonical_route(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    if not text:
        return None
    if "." in text:
        text = text.rsplit(".", 1)[-1].strip()
    key = _NON_ALNUM_RE.sub("_", text).strip("_")
    return _ROUTE_ALIASES.get(key)


def _decision_route(decision: Any) -> str | None:
    if decision is None:
        return None
    if isinstance(decision, str):
        return _canonical_route(decision)
    if isinstance(decision, dict):
        for key in ("route", "mode", "kind", "intent", "tool", "name"):
            value = decision.get(key)
            route = _canonical_route(value)
            if route is not None:
                return route
        return None
    for attr in ("route", "intent", "kind"):
        route = _canonical_route(getattr(decision, attr, None))
        if route is not None:
            return route
    return None


def _disabled_fallback(requested: str, existing: str | None) -> str:
    if existing in _EXISTING_ROUTES:
        return existing
    if requested in {ROUTE_RESEARCH, ROUTE_CODING}:
        return ROUTE_HERMES_TASK
    return ROUTE_CHAT


def map_route(
    request: SemanticRequest | str | None = None,
    *,
    decision: Any = None,
    intent: str | None = None,
    availability: CapabilityAvailability | None = None,
    enabled: bool = True,
) -> IntegrationRoute:
    """Map a semantic request/decision onto an extended integration route.

    Existing ``chat``/``tool``/``hermes_task`` decisions are respected. An
    explicit semantic intent refines a ``hermes_task`` decision to ``research``
    or ``coding`` only when the corresponding handler capability is available;
    otherwise the existing route is retained and the result is marked degraded.
    When ``enabled`` is false, existing chat/tool/hermes_task decisions are
    returned unchanged and extended intents fall back to the existing path.
    """

    if isinstance(request, SemanticRequest):
        if decision is None:
            decision = request.decision
        if intent is None:
            intent = request.intent

    avail = availability if availability is not None else CapabilityAvailability()
    existing = _decision_route(decision)
    requested = _canonical_route(intent) if intent is not None else None
    if requested is None and existing in _EXTENDED_ROUTES | {_BROWSER_INTENT}:
        requested = existing
    if requested is None:
        requested = existing if existing in _EXISTING_ROUTES else ROUTE_CHAT

    source_route = existing if existing is not None else requested

    if not enabled:
        if requested in _EXISTING_ROUTES:
            return IntegrationRoute(
                route=requested,
                reason="phase 7 integration disabled; existing route preserved",
                source_route=source_route,
                enabled=False,
                degraded=False,
                handler_available=True,
                browser_available=avail.browser,
            )
        fallback = _disabled_fallback(requested, existing)
        return IntegrationRoute(
            route=fallback,
            reason=f"phase 7 integration disabled; using existing {fallback} path",
            source_route=source_route,
            enabled=False,
            degraded=True,
            handler_available=fallback in _EXISTING_ROUTES,
            browser_available=avail.browser,
        )

    if requested == _BROWSER_INTENT:
        fallback = (
            existing
            if isinstance(existing, str) and existing in _EXISTING_ROUTES
            else ROUTE_HERMES_TASK
        )
        reason = (
            "browser driver configured; use the browser action API"
            if avail.browser
            else "browser automation unavailable: no contained browser driver"
        )
        return IntegrationRoute(
            route=fallback,
            reason=reason,
            source_route=source_route,
            enabled=True,
            degraded=True,
            handler_available=fallback in _EXISTING_ROUTES,
            browser_available=avail.browser,
        )

    if requested in {ROUTE_RESEARCH, ROUTE_CODING}:
        capable = avail.research if requested == ROUTE_RESEARCH else avail.coding
        if capable:
            return IntegrationRoute(
                route=requested,
                reason=f"semantic request mapped to {requested} with configured handler",
                source_route=source_route,
                enabled=True,
                degraded=False,
                handler_available=True,
                browser_available=avail.browser,
            )
        fallback = (
            existing
            if isinstance(existing, str) and existing in _EXISTING_ROUTES
            else ROUTE_HERMES_TASK
        )
        return IntegrationRoute(
            route=fallback,
            reason=(
                f"{requested} handler unavailable; keeping existing {fallback} path"
            ),
            source_route=source_route,
            enabled=True,
            degraded=True,
            handler_available=False,
            browser_available=avail.browser,
        )

    if requested == ROUTE_CONTROL:
        if avail.control:
            return IntegrationRoute(
                route=ROUTE_CONTROL,
                reason="semantic request mapped to task control",
                source_route=source_route,
                enabled=True,
                degraded=False,
                handler_available=True,
                browser_available=avail.browser,
            )
        fallback = (
            existing
            if isinstance(existing, str) and existing in _EXISTING_ROUTES
            else ROUTE_CHAT
        )
        return IntegrationRoute(
            route=fallback,
            reason=f"task control unavailable; keeping existing {fallback} path",
            source_route=source_route,
            enabled=True,
            degraded=True,
            handler_available=False,
            browser_available=avail.browser,
        )

    # Existing chat/tool/hermes_task routes are preserved as-is.
    return IntegrationRoute(
        route=requested,
        reason=f"existing {requested} routing decision preserved",
        source_route=source_route,
        enabled=True,
        degraded=False,
        handler_available=requested != ROUTE_HERMES_TASK or avail.hermes_task,
        browser_available=avail.browser,
    )


def load_handler(module_name: str, *attrs: str) -> Any | None:
    """Import ``module_name`` on demand and return a callable handler, if any.

    This is the only place pipelines are imported, and only when the caller
    explicitly invokes it. A missing module or failing import returns ``None``
    so the adapter keeps the existing route path.
    """

    if not isinstance(module_name, str) or not module_name.strip():
        return None
    try:
        module = importlib.import_module(module_name)
    except Exception:
        return None
    candidates = attrs or ("run_research", "run_coding", "run", "handle")
    for attr in candidates:
        candidate = getattr(module, attr, None)
        if callable(candidate) or callable(getattr(candidate, "run", None)):
            return candidate
    return None


def load_research_handler() -> Any | None:
    """Resolve a research pipeline handler lazily; never imported at module load."""

    return load_handler(
        "apps.research_pipeline",
        "run_research",
        "research_handler",
        "run",
        "handle",
    )


def load_coding_handler() -> Any | None:
    """Resolve a coding pipeline handler lazily; never imported at module load."""

    return load_handler(
        "apps.coding_pipeline",
        "run_coding",
        "coding_handler",
        "run",
        "handle",
    )


def _clean_text(value: Any, max_len: int = 200) -> str | None:
    if value is None:
        return None
    text = str(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = _SPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    try:
        from core.memory.facts import contains_secret

        if contains_secret(text):
            return None
    except Exception:
        pass
    return text[:max_len]


def _compact_capability_context(language: str, *, browser_available: bool) -> str:
    items: list[Capability] = list(build_capability_context())
    if browser_available:
        items = [
            Capability(
                name="browser_automation",
                available=True,
                evidence="configured contained browser driver",
                limitation="browser actions still require approval for external effects",
            )
            if item.name == "browser_automation"
            else item
            for item in items
        ]
    lang = normalize_language(language)
    labels = _CAPABILITY_LABELS[lang]
    available = ", ".join(item.name for item in items if item.available) or "none"
    unavailable = ", ".join(item.name for item in items if not item.available) or "none"
    return "\n".join(
        [
            labels["header"],
            f"{labels['available']}: {available}",
            f"{labels['unavailable']}: {unavailable}",
            labels["rule"],
        ]
    )


def _resolve_chat_scope(deps: Any, chat_id: str | None, owner_id: str | None) -> str:
    if chat_id is not None and str(chat_id).strip():
        return str(chat_id).strip()
    settings = getattr(deps, "settings", None)
    owner_telegram_id = str(getattr(settings, "owner_telegram_id", "") or "").strip()
    if owner_telegram_id:
        return owner_telegram_id
    if owner_id is not None and str(owner_id).strip():
        return str(owner_id).strip()
    return "<unresolved-owner>"


async def _task_status_fields(
    deps: Any,
    task_id: str | None,
    chat_id: str | None,
    owner_id: str | None,
) -> tuple[str, bool, bool, str | None, bool]:
    """Return (status, partial, cancel_requested, progress, available)."""
    if not task_id:
        return "none", False, False, None, False
    if deps is None:
        return "unavailable", False, False, None, False
    scope = _resolve_chat_scope(deps, chat_id, owner_id)
    try:
        from apps import task_records

        snap_fn = getattr(task_records, "snapshot", None)
        if not callable(snap_fn):
            return "unavailable", False, False, None, False
        snap = await snap_fn(deps, task_id, scope)
    except Exception:
        return "unavailable", False, False, None, False
    if snap is None:
        return "not_found", False, False, None, False
    progress_items = getattr(snap, "progress", ()) or ()
    latest = None
    if progress_items:
        latest = _clean_text(progress_items[-1], 160)
    status = _clean_text(getattr(snap, "status", None), 40) or "unknown"
    return (
        status,
        bool(getattr(snap, "partial", False)),
        bool(getattr(snap, "cancel_requested", False)),
        latest,
        True,
    )


async def _owner_context_text(
    deps: Any,
    text: str,
    *,
    owner_id: str | None,
    chat_id: str | None,
    max_chars: int,
) -> str:
    if deps is None or max_chars <= 0 or not isinstance(text, str) or not text.strip():
        return ""
    try:
        from apps import task_routing_context

        owner_uuid: str | None = None
        if owner_id is not None:
            try:
                owner_uuid = str(uuid.UUID(str(owner_id)))
            except (ValueError, TypeError):
                owner_uuid = None
        if owner_uuid is not None:
            fn = getattr(task_routing_context, "build_router_context_for_owner", None)
            if callable(fn):
                context = await fn(
                    deps,
                    owner_uuid,
                    text,
                    conversation_id=chat_id,
                    max_chars=max_chars,
                )
                rendered = getattr(context, "rendered", "")
                return rendered.strip()[:max_chars] if isinstance(rendered, str) else ""
        fn = getattr(task_routing_context, "build_routing_context", None)
        if callable(fn):
            context = await fn(deps, text, max_chars=max_chars)
            rendered = getattr(context, "rendered", "")
            return rendered.strip()[:max_chars] if isinstance(rendered, str) else ""
    except Exception:
        return ""
    return ""


async def build_context_block(
    deps: Any = None,
    text: str = "",
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    chat_id: str | None = None,
    owner_id: str | None = None,
    max_chars: int = DEFAULT_CONTEXT_CHARS,
    language: str = "en",
    browser_available: bool = False,
) -> ContextBlock:
    """Build a bounded owner/project/task/capability context block.

    Essential task and capability lines are placed first; owner-scoped memory
    context fills only the remaining character budget. The final rendered block
    is always at most ``max_chars`` characters. Failures in DB/memory reads
    degrade to truthful "unavailable"/"none" markers instead of raising.
    """

    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = DEFAULT_CONTEXT_CHARS
    safe_project = _clean_text(project_id, 120)
    safe_task = _clean_text(task_id, 120)
    capability_text = _compact_capability_context(
        language, browser_available=browser_available
    )
    if limit <= 0:
        return ContextBlock(
            rendered="",
            project_id=safe_project,
            task_id=safe_task,
            capabilities=capability_text,
            truncated=bool(safe_project or safe_task),
            browser_available=browser_available,
        )

    status, partial, cancel_requested, latest_progress, _ = await _task_status_fields(
        deps, safe_task, chat_id, owner_id
    )
    task_lines = [
        "[Task]",
        f"project_id: {safe_project or 'none'}",
        f"task_id: {safe_task or 'none'}",
        f"task_status: {status}",
        f"task_partial: {'true' if partial else 'false'}",
        f"task_cancel_requested: {'true' if cancel_requested else 'false'}",
    ]
    if latest_progress:
        task_lines.append(f"task_progress: {latest_progress}")
    task_block = "\n".join(task_lines)
    base = f"{task_block}\n\n{capability_text}"
    truncated = False
    if len(base) > limit:
        # Keep the essential task/capability content inside the hard bound.
        base = base[:limit]
        truncated = True

    owner_rendered = ""
    owner_prefix = "[Owner Context]\n"
    remaining = limit - len(base)
    if remaining >= len(owner_prefix) + MIN_OWNER_CONTEXT_BUDGET + 2:
        owner_budget = remaining - len(owner_prefix) - 2
        owner_rendered = await _owner_context_text(
            deps,
            text,
            owner_id=owner_id,
            chat_id=chat_id,
            max_chars=owner_budget,
        )
        if len(owner_rendered) > owner_budget:
            owner_rendered = owner_rendered[:owner_budget].rstrip()
            truncated = True

    if owner_rendered:
        rendered = f"{base}\n\n{owner_prefix}{owner_rendered}"
    else:
        rendered = base
    if len(rendered) > limit:
        rendered = rendered[:limit]
        truncated = True

    return ContextBlock(
        rendered=rendered,
        project_id=safe_project,
        task_id=safe_task,
        task_status=status,
        task_partial=partial,
        task_cancel_requested=cancel_requested,
        owner_context=owner_rendered,
        capabilities=capability_text,
        truncated=truncated,
        browser_available=browser_available,
    )


def _coerce_handler_result(result: Any, route: str) -> HandlerResult:
    if isinstance(result, HandlerResult):
        if result.route:
            return result
        return HandlerResult(
            status=result.status,
            route=route,
            summary=result.summary,
            partial=result.partial,
            artifacts=result.artifacts,
            data=result.data,
        )
    if isinstance(result, Mapping):
        raw_artifacts = result.get("artifacts")
        artifacts: tuple[dict[str, Any], ...] = ()
        if isinstance(raw_artifacts, (list, tuple)):
            artifacts = tuple(dict(item) for item in raw_artifacts if isinstance(item, Mapping))
        data = result.get("data")
        return HandlerResult(
            status=str(result.get("status") or "succeeded"),
            route=str(result.get("route") or route),
            summary=str(result.get("summary") or ""),
            partial=bool(result.get("partial", False)),
            artifacts=artifacts,
            data=dict(data) if isinstance(data, Mapping) else {},
        )
    if isinstance(result, str):
        return HandlerResult(status="succeeded", route=route, summary=result)
    if result is None:
        return HandlerResult(status="succeeded", route=route)
    return HandlerResult(status="succeeded", route=route, summary=str(result))


async def _invoke_handler(handler: Any, request: HandlerRequest) -> HandlerResult:
    func: Any = None
    if callable(handler):
        func = handler
    elif callable(getattr(handler, "run", None)):
        func = handler.run
    elif callable(getattr(handler, "execute", None)):
        func = handler.execute
    if func is None:
        raise TypeError("handler must be an async callable or expose run()/execute()")
    result = func(request)
    if inspect.isawaitable(result):
        result = await result
    return _coerce_handler_result(result, request.route)


class Phase7Integration:
    """Thin adapter for Phase 7A routing, context, handlers and safety gates."""

    def __init__(
        self,
        *,
        deps: Any = None,
        enabled: bool = True,
        research_handler: Any | None = None,
        coding_handler: Any | None = None,
        control_enabled: bool = True,
        browser_driver: Any | None = None,
        max_context_chars: int = DEFAULT_CONTEXT_CHARS,
        language: str = "en",
    ) -> None:
        self._deps = deps
        self._enabled = bool(enabled)
        self._research_handler = research_handler
        self._coding_handler = coding_handler
        self._control_enabled = bool(control_enabled)
        self._browser_driver = browser_driver
        try:
            self._max_context_chars = max(0, int(max_context_chars))
        except (TypeError, ValueError):
            self._max_context_chars = DEFAULT_CONTEXT_CHARS
        self._language = normalize_language(language)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def research_handler(self) -> Any | None:
        return self._research_handler

    @property
    def coding_handler(self) -> Any | None:
        return self._coding_handler

    @property
    def browser_driver_available(self) -> bool:
        return self._browser_driver is not None

    def set_research_handler(self, handler: Any | None) -> None:
        self._research_handler = handler

    def set_coding_handler(self, handler: Any | None) -> None:
        self._coding_handler = handler

    def availability(self) -> CapabilityAvailability:
        return CapabilityAvailability(
            research=self._research_handler is not None,
            coding=self._coding_handler is not None,
            control=self._control_enabled,
            browser=self.browser_driver_available,
        )

    def capability_available(self, name: str) -> bool:
        """Truthful runtime availability for a capability name."""
        if name == "browser_automation":
            return self.browser_driver_available
        if name == "research":
            return self._enabled and self._research_handler is not None
        if name == "coding":
            return self._enabled and self._coding_handler is not None
        if name == "control":
            return self._enabled and self._control_enabled
        for item in build_capability_context():
            if item.name == name:
                return bool(item.available)
        return False

    def map_route(
        self,
        request: SemanticRequest | str | None = None,
        *,
        intent: str | None = None,
        availability: CapabilityAvailability | None = None,
    ) -> IntegrationRoute:
        return map_route(
            request,
            intent=intent,
            availability=availability if availability is not None else self.availability(),
            enabled=self._enabled,
        )

    async def context_block(
        self,
        request: SemanticRequest | str | None = None,
        *,
        max_chars: int | None = None,
    ) -> ContextBlock:
        if isinstance(request, SemanticRequest):
            text = request.text
            project_id = request.project_id
            task_id = request.task_id
            chat_id = request.chat_id
            owner_id = request.owner_id
        elif isinstance(request, str):
            text = request
            project_id = task_id = chat_id = owner_id = None
        else:
            text = ""
            project_id = task_id = chat_id = owner_id = None
        return await build_context_block(
            self._deps,
            text,
            project_id=project_id,
            task_id=task_id,
            chat_id=chat_id,
            owner_id=owner_id,
            max_chars=self._max_context_chars if max_chars is None else max_chars,
            language=self._language,
            browser_available=self.browser_driver_available,
        )

    def authorize_external_effect(
        self,
        action: str,
        *,
        destination: str | None = None,
        approved: bool = False,
        approval_id: str | None = None,
    ) -> str:
        """Return an approval token or refuse an unapproved external effect."""
        token = approval_id.strip() if isinstance(approval_id, str) else ""
        if approved or token:
            return token or "owner-approved"
        raise ApprovalRequired(
            str(action),
            url=destination,
            reason=(
                f"External effect {action!r} requires explicit owner approval before "
                "execution."
            ),
        )

    async def run_browser_action(
        self,
        request: BrowserRequest,
        *,
        approved: bool | str = False,
    ) -> dict[str, Any]:
        """Execute a contained browser action or refuse truthfully.

        Approval is enforced before driver availability for external effects so
        an unapproved submission is always refused as unapproved. With no
        configured driver, every action (including read-only navigation) is
        refused instead of returning a false success claim.
        """
        if not isinstance(request, BrowserRequest):
            raise TypeError("run_browser_action expects a BrowserRequest")
        preview = prepare_action(request, approved=approved)
        if not self.browser_driver_available:
            raise BrowserDriverUnavailable(
                "No contained browser driver is available; browser action refused. "
                "See docs/phase07/BROWSER_GAP.md."
            )
        driver = self._browser_driver
        if driver is None:
            raise BrowserDriverUnavailable(
                "No contained browser driver is configured; browser action refused."
            )
        func: Any = None
        if callable(driver):
            func = driver
        elif callable(getattr(driver, "execute", None)):
            func = driver.execute
        elif callable(getattr(driver, "run", None)):
            func = driver.run
        if func is None:
            raise BrowserDriverUnavailable(
                "Configured browser driver is not callable; browser action refused."
            )
        assert func is not None
        result = func(request)
        if inspect.isawaitable(result):
            result = await result
        return {
            "schema": "sahayak.phase07.browser_result.v1",
            "action": preview["action"],
            "url": preview["url"],
            "driver_available": True,
            "executed": True,
            "approval_id": preview.get("approval_id"),
            "result": result,
        }

    async def execute(
        self,
        request: SemanticRequest,
        *,
        availability: CapabilityAvailability | None = None,
    ) -> HandlerResult:
        """Route and (for research/coding) invoke the wired handler.

        Existing chat/tool/hermes_task/control paths are delegated back to the
        lead's existing runtime rather than reimplemented here. External effects
        without an approval identifier are refused before any handler runs.
        """
        if not isinstance(request, SemanticRequest):
            raise TypeError("execute expects a SemanticRequest")
        intent_route = _canonical_route(request.intent) if request.intent else None
        if intent_route == _BROWSER_INTENT and not self.browser_driver_available:
            raise BrowserDriverUnavailable(
                "No contained browser driver is available; browser action refused. "
                "See docs/phase07/BROWSER_GAP.md."
            )
        route = self.map_route(request, availability=availability)
        if request.external_effect:
            self.authorize_external_effect(
                route.route,
                destination=request.project_id,
                approved=bool(request.approval_id),
                approval_id=request.approval_id,
            )
        if not self._enabled:
            return HandlerResult(
                status="delegated",
                route=route.route,
                summary=f"integration disabled; using existing {route.route} path",
                data={"reason": route.reason, "degraded": route.degraded},
            )
        if route.route == ROUTE_RESEARCH:
            if self._research_handler is None:
                return HandlerResult(
                    status="refused",
                    route=route.route,
                    summary="research handler is not configured",
                )
            context = await self.context_block(request)
            result = await _invoke_handler(
                self._research_handler,
                HandlerRequest(
                    text=request.text,
                    route=route.route,
                    task_id=request.task_id,
                    project_id=request.project_id,
                    owner_id=request.owner_id,
                    chat_id=request.chat_id,
                    context=context.rendered,
                    approval_id=request.approval_id,
                ),
            )
            return _coerce_handler_result(result, route.route)
        if route.route == ROUTE_CODING:
            if self._coding_handler is None:
                return HandlerResult(
                    status="refused",
                    route=route.route,
                    summary="coding handler is not configured",
                )
            context = await self.context_block(request)
            result = await _invoke_handler(
                self._coding_handler,
                HandlerRequest(
                    text=request.text,
                    route=route.route,
                    task_id=request.task_id,
                    project_id=request.project_id,
                    owner_id=request.owner_id,
                    chat_id=request.chat_id,
                    context=context.rendered,
                    approval_id=request.approval_id,
                ),
            )
            return _coerce_handler_result(result, route.route)
        return HandlerResult(
            status="delegated",
            route=route.route,
            summary=f"handled by existing {route.route} path",
            data={"reason": route.reason, "degraded": route.degraded},
        )


__all__ = [
    "DEFAULT_CONTEXT_CHARS",
    "INTEGRATION_ROUTES",
    "ROUTE_CHAT",
    "ROUTE_CODING",
    "ROUTE_CONTROL",
    "ROUTE_HERMES_TASK",
    "ROUTE_RESEARCH",
    "ROUTE_TOOL",
    "BrowserDriverUnavailable",
    "CapabilityAvailability",
    "CodingHandler",
    "ContextBlock",
    "HandlerRequest",
    "HandlerResult",
    "IntegrationRoute",
    "Phase7Integration",
    "ResearchHandler",
    "SemanticRequest",
    "build_context_block",
    "load_coding_handler",
    "load_handler",
    "load_research_handler",
    "map_route",
]
