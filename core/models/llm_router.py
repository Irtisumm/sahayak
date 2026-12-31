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
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import httpx
import structlog
from pydantic import BaseModel

from core.api_budget import BudgetExceeded, RequestBudget
from core.config import Settings
from core.models.provider_runtime import (
    ProviderCompleter,
    ProviderRuntime,
    ProviderRuntimeError,
    SecretResolver,
)
from core.security.error_sanitizer import sanitize_error

if TYPE_CHECKING:
    from core.models.provider_registry import ProviderConfigProtocol

log = structlog.get_logger("core.models.llm_router")

_Alias = Literal["fast", "smart"]

# A dynamic provider route is explicit: "provider://<uuid>" or a bare provider
# UUID selects the persisted registry route; every other mode_override value
# flows to the legacy environment route unchanged.
_PROVIDER_ROUTE_PREFIX = "provider://"


class OwnerResolver(Protocol):
    """Resolves the application's owner identity; returns ``None`` when unset."""

    async def resolve_owner_id(self) -> uuid.UUID | None: ...


class ProviderSelector(Protocol):
    """Resolves a persisted explicit selection and validates its active route."""

    async def load_active_selection(self) -> str | None: ...

    async def select_active(self, provider_id: str) -> ProviderConfigProtocol | None: ...


class _NoopSecretResolver:
    """Satisfy runtime injection for auth_method=none without resolving secrets."""

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        raise RuntimeError("unauthenticated provider cannot resolve secrets")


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


@dataclass(frozen=True, slots=True)
class PinnedSelection:
    """Immutable route identity pinned for one request or task.

    This deliberately carries no provider details or credential material.
    The selector/runtime still revalidates the provider at dispatch time.
    """

    provider_id: str
    source: Literal["active", "explicit"]


class LLMClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        budget: RequestBudget | None = None,
        provider_vault: SecretResolver | None = None,
        provider_completer: ProviderCompleter | None = None,
        provider_selector: ProviderSelector | None = None,
        owner_resolver: OwnerResolver | None = None,
    ) -> None:
        self.settings = settings
        # Enforced at the transmission boundary: every cloud attempt (including a
        # retry) takes a reservation, and a cloud client with NO budget fails
        # closed rather than sending unauthorised requests.
        self._budget = budget
        self._transport = transport
        # Explicit registry route dependencies. None => route unavailable; the
        # legacy environment route is untouched.
        self._provider_vault = provider_vault
        self._provider_completer = provider_completer
        self._provider_selector = provider_selector
        self._owner_resolver = owner_resolver
        self._provider_runtime: ProviderRuntime | None = None
        self._local_ok: bool | None = None
        self._local_checked_at: float = 0.0
        self._warned: set[str] = set()
        self.last_error: str | None = None
        self._pinned_selection: ContextVar[PinnedSelection | None] = ContextVar(
            f"llm_pinned_selection_{id(self)}", default=None
        )
        self._selection_scope_active: ContextVar[bool] = ContextVar(
            f"llm_selection_scope_active_{id(self)}", default=False
        )
        self._selection_scope_error: ContextVar[bool] = ContextVar(
            f"llm_selection_scope_error_{id(self)}", default=False
        )

    @property
    def current_selection(self) -> PinnedSelection | None:
        """Return the selection pinned by the active scope, if any."""
        return self._pinned_selection.get()

    @asynccontextmanager
    async def selection_scope(self) -> AsyncIterator[PinnedSelection | None]:
        """Pin the persisted active provider for one request or task.

        The selection is loaded once on entry. Nested calls use the same
        provider even if the persisted selection changes while the scope is
        active. Explicit ``mode_override`` values still take precedence.
        """
        token: Token[PinnedSelection | None] | None = None
        active_token: Token[bool] | None = None
        error_token: Token[bool] | None = None
        outermost = not self._selection_scope_active.get()
        try:
            pinned = (
                self._pinned_selection.get()
                if not outermost
                else await self._load_pinned_selection()
            )
            token = self._pinned_selection.set(pinned)
            active_token = self._selection_scope_active.set(True)
            error_token = self._selection_scope_error.set(
                self._selection_scope_error.get() if not outermost else False
            )
            yield pinned
        except Exception:
            if error_token is not None:
                self._selection_scope_error.set(True)
            raise
        finally:
            if error_token is not None:
                self._selection_scope_error.reset(error_token)
            if active_token is not None:
                self._selection_scope_active.reset(active_token)
            if token is not None:
                self._pinned_selection.reset(token)

    async def _load_pinned_selection(self) -> PinnedSelection | None:
        selector = self._provider_selector
        if selector is None:
            return None
        try:
            selected = await selector.load_active_selection()
        except Exception:
            raise LLMUnavailable("active provider selection could not be loaded") from None
        if selected is None:
            return None
        provider_id = _parse_provider_request_id(selected)
        if provider_id is None:
            raise LLMUnavailable("active provider selection is invalid")
        return PinnedSelection(provider_id=provider_id, source="active")

    async def complete(
        self,
        alias: _Alias,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 800,
        mode_override: str | None = None,
    ) -> LLMResult:
        start = time.monotonic()
        provider_request_id = _parse_provider_request_id(mode_override)
        if provider_request_id is None and mode_override in {None, "auto"}:
            pinned = self._pinned_selection.get()
            selection_failed = self._selection_scope_error.get()
            if pinned is not None:
                provider_request_id = pinned.provider_id
            elif selection_failed:
                raise LLMUnavailable("active provider selection could not be resolved")
            elif self._provider_selector is not None and not self._selection_scope_active.get():
                pinned = await self._load_pinned_selection()
                if pinned is not None:
                    provider_request_id = pinned.provider_id
        mode = (
            "provider"
            if provider_request_id is not None
            else await self._resolve_mode(mode_override)
        )
        model, text, input_tokens, output_tokens = await self._dispatch(
            mode, alias, messages, max_tokens, provider_request_id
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
            # Token Harbor/cloud is preferred when explicitly authorized; local
            # Ollama remains an optional runtime when no cloud route is configured.
            if self._cloud_configured():
                return "cloud"
            if await self._local_available():
                return "local"
            raise LLMUnavailable("cloud কনফিগার করা নেই এবং Ollama reachable না")
        if mode == "local":
            if await self._local_available():
                return "local"
            raise LLMUnavailable(f"Ollama reachable না: {self.settings.ollama_base_url}")
        if mode == "cloud":
            if self._cloud_configured():
                return "cloud"
            raise LLMUnavailable(
                "cloud LLM কনফিগার করা নেই (LLM_ALLOW_CLOUD=true, model ও key প্রয়োজন)"
            )
        return "fake"  # explicit test mode only

    async def _dispatch(
        self,
        mode: str,
        alias: _Alias,
        messages: list[dict[str, Any]],
        max_tokens: int,
        provider_request_id: str | None = None,
    ) -> tuple[str, str, int, int]:
        if mode == "fake":
            return self._fake(messages)
        if mode == "provider":
            if provider_request_id is None:
                raise LLMUnavailable("provider route requires an explicit provider ID")
            return await self._complete_provider_route(provider_request_id, messages, max_tokens)
        providers = {"local": ["local"], "cloud": ["cloud"]}.get(mode, [])
        last_error = "unknown"
        for provider in providers:
            try:
                return await self._retry(provider, alias, messages, max_tokens)
            except BudgetExceeded:
                raise
            except Exception as exc:
                # QA fix: provider error text can echo a masked key; sanitise
                # BEFORE it reaches logs (single source: error_sanitizer).
                self.last_error = sanitize_error(str(exc), self._error_key())
                self._warn_once("llm.fallback", provider=provider, reason=self.last_error)
                last_error = self.last_error
        raise LLMUnavailable(f"no live provider answered after retries: {last_error}")

    async def _complete_provider(
        self, provider: str, alias: _Alias, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        if provider == "local":
            return await self._complete_local(alias, messages, max_tokens)
        if provider == "cloud":
            return await self._complete_cloud(messages, max_tokens)
        return self._fake(messages)

    async def _complete_provider_route(
        self, provider_request_id: str, messages: list[dict[str, Any]], max_tokens: int
    ) -> tuple[str, str, int, int]:
        """Explicit registry route: no fallback, no retry, same caller budget."""
        selector = self._provider_selector
        owner_resolver = self._owner_resolver
        if selector is None or owner_resolver is None:
            raise LLMUnavailable("registry provider route is not configured")
        if self._budget is None:
            raise BudgetExceeded("registry provider route requires the caller RequestBudget")
        provider = await selector.select_active(provider_request_id)
        if provider is None:
            raise LLMUnavailable("no active validated registry provider matches the explicit ID")
        owner_id = await owner_resolver.resolve_owner_id()
        if owner_id is None:
            raise LLMUnavailable("owner identity is not configured")
        if provider.auth_method == "secret_ref" and self._provider_vault is None:
            raise LLMUnavailable("provider secret vault is not configured")
        if self._provider_completer is None:
            raise LLMUnavailable("provider completion adapter is not configured")
        if provider.auth_method == "none" and self._provider_vault is None:
            # ProviderRuntime still requires a resolver object for unauthenticated
            # records; its resolver is never called for auth_method=none.
            vault: SecretResolver = _NoopSecretResolver()
        else:
            vault = cast(SecretResolver, self._provider_vault)
        runtime = self._provider_runtime
        if runtime is None:
            runtime = ProviderRuntime(
                vault=vault,
                completer=self._provider_completer,
            )
            self._provider_runtime = runtime
        try:
            result = await runtime.complete(
                provider,
                [dict(message) for message in messages],
                owner_id=str(owner_id),
                budget=self._budget,
                max_output_tokens=min(max_tokens, self.settings.llm_max_output_tokens),
            )
        except BudgetExceeded:
            raise
        except ProviderRuntimeError as exc:
            raise LLMUnavailable(str(exc)) from None
        text = str(result.get("text") or "").strip()
        usage = result.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        input_tokens = int(usage.get("prompt_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or 0)
        return provider.model_id, text, input_tokens, output_tokens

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
        model = (self.settings.llm_model_cloud or "").strip()
        # Defense-in-depth at the transmission boundary: even a direct internal
        # dispatch cannot leave the host without explicit owner authorization,
        # a model id, and a scoped cloud key.
        if not self.settings.llm_allow_cloud:
            raise LLMUnavailable("cloud LLM is not authorized (LLM_ALLOW_CLOUD=true required)")
        if not model:
            raise LLMUnavailable("cloud LLM model is not configured (LLM_MODEL_CLOUD)")
        api_key = self._cloud_key_for_model(model)
        if not api_key:
            raise LLMUnavailable("cloud LLM API key is not configured")
        if self._budget is None:
            raise BudgetExceeded(
                "cloud LLM requires a RequestBudget; refusing an unbudgeted outbound request"
            )

        upstream = model.split("/", 1)[-1]
        effective_max_tokens = max(
            1, min(int(max_tokens), int(self.settings.llm_max_output_tokens))
        )
        est_input = max(1, sum(len(str(m.get("content") or "")) for m in messages) // 3)
        # Import/configure LiteLLM BEFORE taking a reservation: a missing optional
        # dependency is a local failure and must never consume a request slot.
        import litellm

        litellm.suppress_debug_info = True
        litellm.num_retries = 0
        # Budget enforcement stays at the actual outbound inference boundary:
        # the reservation happens BEFORE the LiteLLM call, and every retry takes
        # its own reservation (never an unbudgeted transmission).
        reservation = self._budget.reserve(
            upstream,
            est_input_tokens=est_input,
            max_output_tokens=effective_max_tokens,
        )
        # ENDPOINT ISOLATION: an explicit endpoint always wins. Otherwise the
        # OpenRouter default applies ONLY to an openrouter/* model - a blank
        # endpoint for an OpenAI/Gemini/Anthropic model must use that provider's
        # own default, never silently send its key to OpenRouter.
        is_openrouter = model.startswith("openrouter/")
        api_base = (self.settings.llm_cloud_base_url or "").strip() or None
        if api_base is None and is_openrouter:
            api_base = "https://openrouter.ai/api/v1"
        # CREDENTIAL ISOLATION: the legacy OpenRouter key is only ever attached to
        # an OpenRouter model.
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "api_key": api_key,
            "max_tokens": effective_max_tokens,
            "timeout": self.settings.llm_timeout_seconds,
            # The router owns retries (each one re-reserves the budget); LiteLLM's
            # own retry loop must never issue unbudgeted additional transmissions.
            "num_retries": 0,
        }
        if api_base is not None:
            kwargs["api_base"] = api_base

        response = await litellm.acompletion(**kwargs)
        response_model, text, input_tokens, output_tokens = _from_response(response)
        # QA fix: reconcile provider-reported usage against the reservation so the
        # ledger is honest when the estimate missed (tools schema, etc.).
        if input_tokens:
            self._budget.reconcile_input(
                upstream,
                reserved_input=est_input,
                actual_input=input_tokens,
                reservation_id=reservation.reservation_id,
            )
        if output_tokens:
            self._budget.reconcile_output(
                upstream,
                reserved_output=effective_max_tokens,
                actual_output=output_tokens,
                reservation_id=reservation.reservation_id,
            )
        return response_model, text, input_tokens, output_tokens

    def _fake(self, messages: list[dict[str, Any]]) -> tuple[str, str, int, int]:
        last = _last_user_text(messages)
        return "fake", f"[fake] আপনি লিখেছেন: {last}", 0, 0

    async def _retry(
        self,
        provider: str,
        alias: _Alias,
        messages: list[dict[str, Any]],
        max_tokens: int,
        attempts: int | None = None,
    ) -> tuple[str, str, int, int]:
        if attempts is None:
            # Bounded by configuration (0-3). ``llm_max_retries`` counts RETRIES,
            # so total attempts = retries + 1. Never unbounded.
            attempts = max(1, min(4, int(self.settings.llm_max_retries) + 1))
        for i in range(attempts):
            try:
                return await self._complete_provider(provider, alias, messages, max_tokens)
            except (BudgetExceeded, LLMUnavailable):
                # Never retried: a spent authorization or a missing gate/model/key
                # must not be re-attempted.
                raise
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
        """Cloud needs a model, a key, AND explicit authorization.

        A key lying in `.env` must never be enough to trigger outbound calls:
        `LLM_ALLOW_CLOUD=true` is the owner's explicit opt-in.
        """
        model = (self.settings.llm_model_cloud or "").strip()
        return bool(
            self.settings.llm_allow_cloud
            and self.settings.llm_model_cloud
            and model
            and self._cloud_key_for_model(model)
        )

    def _cloud_key_for_model(self, model: str | None = None) -> str:
        """Select only the credential that belongs to the configured model/provider."""
        selected = (model if model is not None else (self.settings.llm_model_cloud or "")).strip()
        key = (self.settings.llm_cloud_api_key or "").strip()
        if not key and selected.startswith("openrouter/"):
            key = (self.settings.openrouter_api_key or "").strip()
        return key

    def _error_key(self) -> str:
        """The provider credential most likely to be echoed in an error."""
        return self._cloud_key_for_model()

    def _warn_once(self, event: str, **kwargs: Any) -> None:
        if event not in self._warned:
            self._warned.add(event)
            log.warning(event, **kwargs)


def _parse_provider_request_id(mode_override: str | None) -> str | None:
    """Return a canonical ID only for an explicit registry route selection."""
    if mode_override is None:
        return None
    candidate = mode_override.removeprefix(_PROVIDER_ROUTE_PREFIX)
    if mode_override.startswith(_PROVIDER_ROUTE_PREFIX) or candidate != mode_override:
        try:
            return str(uuid.UUID(candidate))
        except (ValueError, AttributeError):
            raise LLMUnavailable("explicit provider route requires a valid provider ID") from None
    try:
        return str(uuid.UUID(mode_override))
    except (ValueError, AttributeError):
        return None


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
