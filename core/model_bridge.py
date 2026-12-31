"""Sahayak Model Bridge — loopback, OpenAI-compatible, explicitly bounded.

Purpose: let Hermes reach cloud/local models through Sahayak's existing LiteLLM
adapter, using Hermes' own *supported* provider-plugin mechanism rather than
patching upstream. Hermes sees an OpenAI-compatible endpoint; Sahayak owns
credentials, provider selection, bounds and error handling.

Guarantees (each is enforced in code, not documented and hoped for):

* loopback bind only (127.0.0.1) and a required bearer token;
* explicit provider selection: only ids listed in ``MODELS`` are accepted, and
  each maps to exactly one provider + upstream model — never a silent fallback;
* no retries: the engine is called once; a failure returns 502;
* bounded: ``max_tokens`` is clamped, requests are size-capped, and a wall-clock
  timeout applies;
* tool schemas pass through untouched and ``tool_calls`` are returned verbatim,
  so Hermes keeps its function-calling behaviour;
* credentials come from environment variables at launch; the key never appears
  in argv, logs, or responses.

Run (dev):
    SAHAYAK_BRIDGE_TOKEN=<random> python -m core.model_bridge --port 8791
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

from core.api_budget import PRICES, BudgetExceeded, Price, RequestBudget

MAX_REQUEST_BYTES: Final = 256 * 1024
MAX_OUTPUT_TOKENS_CAP: Final = 512
DEFAULT_TIMEOUT_SECONDS: Final = 60.0
_SELECTION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_AUTH_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$"
)


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """One accepted model id and the single upstream it may reach."""

    provider: str  # "gemini" | "openai" | "ollama"
    upstream_model: str
    api_key_env: str | None = None
    base_url: str | None = None


#: Explicit allow-list. Anything else is refused — no implicit routing.
MODELS: Final[dict[str, ModelRoute]] = {
    "sahayak-gemini-flash-lite": ModelRoute("gemini", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
    "sahayak-gpt-4o-mini": ModelRoute("openai", "gpt-4o-mini", "OPENAI_API_KEY"),
    # Token Harbor (OpenAI-compatible surface), Agent-Pass-covered, tool-capable.
    "sahayak-qwen37-flash": ModelRoute(
        "openai", "qwen3.7-flash", "TOKEN_HARBOR_API_KEY", "https://tokenharbor.ai/v1"
    ),
    "sahayak-qwen3-4b": ModelRoute("ollama", "qwen3:4b", None, "http://localhost:11434/v1"),
}


@dataclass(frozen=True, slots=True)
class ProviderSelection:
    """Credential-free, immutable approved provider mapping resolved server-side."""

    provider_id: str
    provider_name: str
    model_id: str
    base_url: str
    auth_ref: str | None
    pricing_in_per_million: float
    pricing_out_per_million: float
    context_window: int
    max_output_tokens: int
    timeout_seconds: float
    capabilities: tuple[str, ...]
    config_hash: str
    version: int
    historical_snapshot: bool = False
    pricing_model: str = "token"
    fixed_cost_usd: float = 0.0
    included_input_tokens: int | None = None
    included_output_tokens: int | None = None


class ProviderSelectionResolver(Protocol):
    """Resolve an opaque request selection to one owner-scoped provider mapping."""

    async def resolve_selection(
        self,
        *,
        selection_id: str | None,
        selection_version: int | None = None,
        selection_config_hash: str | None = None,
    ) -> ProviderSelection | None: ...


class DynamicCompleter(Protocol):
    """Async provider adapter; receives only a credential-free selection record."""

    def __call__(
        self,
        selection: ProviderSelection,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> Awaitable[dict[str, Any]]: ...


@dataclass(slots=True)
class BridgeConfig:
    token: str
    # Mandatory: the bridge must never serve unbudgeted requests (QA finding).
    budget: Any
    host: str = "127.0.0.1"
    port: int = 8791
    max_output_tokens: int = MAX_OUTPUT_TOKENS_CAP
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    # Optional single-profile restriction: when set, only these explicit ids are
    # accepted/listed. The production Hermes bridge exposes exactly one model.
    visible_models: frozenset[str] | None = None
    provider_selection_resolver: ProviderSelectionResolver | None = None
    dynamic_completer: DynamicCompleter | None = None

    def __post_init__(self) -> None:
        if self.budget is None:
            raise BudgetExceeded(
                "BridgeConfig requires a RequestBudget; serving unbudgeted "
                "requests is forbidden (QA finding)"
            )
        if self.visible_models is not None:
            if not self.visible_models:
                raise ValueError("visible_models must contain at least one model id")
            unknown = sorted(self.visible_models - set(MODELS))
            if unknown:
                raise ValueError(f"visible_models contains unknown model id(s): {unknown}")
        if (self.provider_selection_resolver is None) != (self.dynamic_completer is None):
            raise ValueError(
                "provider_selection_resolver and dynamic_completer must be configured together"
            )


class BridgeError(Exception):
    """Client-visible failure: carries an HTTP status and a safe message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


Completer = Callable[..., dict[str, Any]]


def _token_ok(expected: str, provided: str) -> bool:
    return bool(expected) and hmac.compare_digest(expected, provided)


def _clamp_tokens(requested: Any, cap: int) -> int:
    try:
        value = int(requested)
    except (TypeError, ValueError):
        value = cap
    return max(1, min(value, cap))


def _visible_model_ids(config: BridgeConfig) -> tuple[str, ...]:
    """Model ids this bridge profile accepts and lists (single model in production)."""
    if config.visible_models is None:
        return tuple(sorted(MODELS))
    return tuple(sorted(config.visible_models))


def _validate_selection(selection: ProviderSelection) -> None:
    if not isinstance(selection.provider_id, str) or not _SELECTION_ID_RE.fullmatch(
        selection.provider_id
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if not isinstance(selection.provider_name, str) or not selection.provider_name.strip():
        raise BridgeError(403, "provider selection is not authorized")
    if not isinstance(selection.model_id, str) or not _SELECTION_ID_RE.fullmatch(
        selection.model_id
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if not isinstance(selection.base_url, str) or not selection.base_url.strip():
        raise BridgeError(403, "provider selection is not authorized")
    try:
        split = urlsplit(selection.base_url)
    except ValueError:
        raise BridgeError(403, "provider selection is not authorized") from None
    if split.scheme not in {"http", "https"} or not split.hostname:
        raise BridgeError(403, "provider selection is not authorized")
    if split.username or split.password or split.query or split.fragment:
        raise BridgeError(403, "provider selection is not authorized")
    if selection.auth_ref is not None and not _AUTH_REF_RE.fullmatch(selection.auth_ref):
        raise BridgeError(403, "provider selection is not authorized")
    if not isinstance(selection.capabilities, tuple) or not all(
        isinstance(capability, str) and capability for capability in selection.capabilities
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if (
        not isinstance(selection.pricing_in_per_million, (int, float))
        or isinstance(selection.pricing_in_per_million, bool)
        or not math.isfinite(selection.pricing_in_per_million)
        or selection.pricing_in_per_million < 0
        or not isinstance(selection.pricing_out_per_million, (int, float))
        or isinstance(selection.pricing_out_per_million, bool)
        or not math.isfinite(selection.pricing_out_per_million)
        or selection.pricing_out_per_million < 0
        or not isinstance(selection.context_window, int)
        or isinstance(selection.context_window, bool)
        or selection.context_window < 1
        or not isinstance(selection.max_output_tokens, int)
        or isinstance(selection.max_output_tokens, bool)
        or selection.max_output_tokens < 1
        or not isinstance(selection.timeout_seconds, (int, float))
        or isinstance(selection.timeout_seconds, bool)
        or not math.isfinite(selection.timeout_seconds)
        or selection.timeout_seconds <= 0
        or not isinstance(selection.config_hash, str)
        or not selection.config_hash
        or not isinstance(selection.version, int)
        or isinstance(selection.version, bool)
        or selection.version < 1
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if selection.pricing_model not in {"token", "fixed_subscription"}:
        raise BridgeError(403, "provider selection is not authorized")
    if (
        not isinstance(selection.fixed_cost_usd, (int, float))
        or isinstance(selection.fixed_cost_usd, bool)
        or not math.isfinite(selection.fixed_cost_usd)
        or selection.fixed_cost_usd < 0
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if selection.pricing_model == "fixed_subscription":
        if selection.pricing_in_per_million != 0.0 or selection.pricing_out_per_million != 0.0:
            raise BridgeError(403, "provider selection is not authorized")
        if selection.fixed_cost_usd <= 0:
            raise BridgeError(403, "provider selection is not authorized")
        if (
            not isinstance(selection.included_input_tokens, int)
            or isinstance(selection.included_input_tokens, bool)
            or selection.included_input_tokens < 0
            or not isinstance(selection.included_output_tokens, int)
            or isinstance(selection.included_output_tokens, bool)
            or selection.included_output_tokens < 1
        ):
            raise BridgeError(403, "provider selection is not authorized")


def _validate_selection_pricing(selection: ProviderSelection) -> None:
    if not math.isfinite(selection.pricing_in_per_million) or not math.isfinite(
        selection.pricing_out_per_million
    ):
        raise BridgeError(403, "provider selection is not authorized")
    if selection.pricing_model == "fixed_subscription":
        return


def _validate_selection_id(selection_id: Any) -> str | None:
    if selection_id is None:
        return None
    if not isinstance(selection_id, str) or not _SELECTION_ID_RE.fullmatch(selection_id):
        raise BridgeError(400, "selection_id must be an opaque identifier")
    return selection_id


def _validate_selection_snapshot(payload: dict[str, Any]) -> tuple[int | None, str | None]:
    version = payload.get("selection_version")
    config_hash = payload.get("selection_config_hash")
    if version is None and config_hash is None:
        return None, None
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
        or not isinstance(config_hash, str)
        or not re.fullmatch(r"[0-9a-f]{64}", config_hash)
    ):
        raise BridgeError(400, "provider snapshot is invalid")
    return version, config_hash


async def _resolve_selection(
    config: BridgeConfig,
    selection_id: str | None,
    selection_version: int | None = None,
    selection_config_hash: str | None = None,
) -> ProviderSelection | None:
    if config.provider_selection_resolver is None:
        if selection_id is not None:
            raise BridgeError(403, "provider selection is not authorized")
        return None
    try:
        selection = await config.provider_selection_resolver.resolve_selection(
            selection_id=selection_id,
            selection_version=selection_version,
            selection_config_hash=selection_config_hash,
        )
    except Exception:
        raise BridgeError(502, "provider selection could not be resolved") from None
    if selection is None:
        if selection_id is not None:
            raise BridgeError(403, "provider selection is not authorized")
        return None
    if not isinstance(selection, ProviderSelection):
        raise BridgeError(403, "provider selection is not authorized")
    if selection_id is not None and selection.provider_id != selection_id:
        raise BridgeError(403, "provider selection is not authorized")
    if selection_version is not None and selection.version != selection_version:
        raise BridgeError(403, "provider snapshot is not authorized")
    if selection_config_hash is not None and not hmac.compare_digest(
        selection.config_hash, selection_config_hash
    ):
        raise BridgeError(403, "provider snapshot is not authorized")
    if (selection_version is None) != (selection_config_hash is None):
        raise BridgeError(400, "provider snapshot is invalid")
    if (selection_version is not None) != selection.historical_snapshot:
        raise BridgeError(403, "provider snapshot is not authorized")
    _validate_selection(selection)
    _validate_selection_pricing(selection)
    _validate_selection_budget_price(config, selection)
    return selection


def _selection_budget_key(selection: ProviderSelection) -> str:
    return selection.model_id


def _validate_selection_budget_price(config: BridgeConfig, selection: ProviderSelection) -> None:
    if selection.pricing_model == "fixed_subscription":
        return
    price = config.budget.prices.get(selection.model_id)
    if price is None:
        # The resolver is a trusted server-side adapter and returns only an
        # active, validated, owner-scoped approved record. Its reviewed price
        # metadata is the sole source for dynamic model reservations.
        price = Price(
            selection.pricing_in_per_million,
            selection.pricing_out_per_million,
        )
        config.budget.prices[selection.model_id] = price
    if not math.isclose(
        selection.pricing_in_per_million, price.input_per_m, rel_tol=0, abs_tol=1e-12
    ) or not math.isclose(
        selection.pricing_out_per_million, price.output_per_m, rel_tol=0, abs_tol=1e-12
    ):
        raise BridgeError(403, "provider selection is not authorized")


def _selection_output_cap(config: BridgeConfig, selection: ProviderSelection) -> int:
    return max(1, min(config.max_output_tokens, selection.max_output_tokens))


def _selection_timeout(config: BridgeConfig, selection: ProviderSelection) -> float:
    return max(0.1, min(config.timeout_seconds, selection.timeout_seconds))


def _selection_estimate(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
    return max(
        1,
        sum(len(str(m.get("content") or "")) for m in messages) // 3
        + (len(json.dumps(tools)) // 3 if tools else 0),
    )


def _validate_subscription_usage(
    result: dict[str, Any], reserved_input: int, reserved_output: int
) -> None:
    usage = result.get("usage") or {}
    if not isinstance(usage, dict):
        raise BridgeError(502, "provider returned invalid usage metadata")
    actual_input = usage.get("prompt_tokens")
    actual_output = usage.get("completion_tokens")
    if actual_input is not None and (
        not isinstance(actual_input, int)
        or isinstance(actual_input, bool)
        or actual_input < 0
        or actual_input > reserved_input
    ):
        raise BridgeError(502, "provider subscription usage exceeded input allowance")
    if actual_output is not None and (
        not isinstance(actual_output, int)
        or isinstance(actual_output, bool)
        or actual_output < 0
        or actual_output > reserved_output
    ):
        raise BridgeError(502, "provider subscription usage exceeded output allowance")


def _reconcile_budget(
    config: BridgeConfig,
    budget_model: str,
    reservation: Any,
    result: dict[str, Any],
    est_input: int,
) -> None:
    usage = result.get("usage") or {}
    actual_input = int(usage.get("prompt_tokens", 0) or 0)
    if actual_input:
        config.budget.reconcile_input(
            budget_model,
            reserved_input=est_input,
            actual_input=actual_input,
            reservation_id=reservation.reservation_id,
        )
    actual_output = int(usage.get("completion_tokens", 0) or 0)
    if actual_output > 0:
        config.budget.reconcile_output(
            budget_model,
            reserved_output=reservation.output_tokens,
            actual_output=actual_output,
            reservation_id=reservation.reservation_id,
        )


async def handle_chat_async(
    payload: dict[str, Any], config: BridgeConfig, completer: Completer
) -> dict[str, Any]:
    """Validate, bound and execute one chat completion. Single attempt."""
    model_id = str(payload.get("model") or "")
    selection_id = _validate_selection_id(payload.get("selection_id"))
    selection_version, selection_config_hash = _validate_selection_snapshot(payload)
    allowed = _visible_model_ids(config)
    route = MODELS.get(model_id) if model_id in allowed else None
    if route is None:
        raise BridgeError(400, f"unknown model {model_id!r}; allowed: {list(allowed)}")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BridgeError(400, "messages must be a non-empty list")

    tools = payload.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise BridgeError(400, "tools must be a list when present")
    tool_choice = payload.get("tool_choice")
    if tool_choice is not None and not isinstance(tool_choice, (str, dict)):
        raise BridgeError(400, "tool_choice must be a string or object when present")

    if selection_version is not None and selection_id is None:
        raise BridgeError(400, "provider snapshot requires selection_id")
    selection = await _resolve_selection(
        config, selection_id, selection_version, selection_config_hash
    )
    if selection is not None:
        if config.dynamic_completer is None:
            raise BridgeError(403, "provider selection is not authorized")
        max_tokens = _clamp_tokens(
            payload.get("max_tokens"), _selection_output_cap(config, selection)
        )
        est_input = _selection_estimate(messages, tools)
        if est_input + max_tokens > selection.context_window:
            raise BridgeError(400, "request exceeds provider context window")
        if selection.pricing_model == "fixed_subscription" and (
            est_input > (selection.included_input_tokens or 0)
            or max_tokens > (selection.included_output_tokens or 0)
        ):
            raise BridgeError(400, "request exceeds subscription token allowance")
        if tools and "tools" not in selection.capabilities:
            raise BridgeError(403, "provider selection does not support tools")
        call_price: Price | None = None
        fixed_cost = 0.0
        if selection.pricing_model == "fixed_subscription":
            call_price = Price(0.0, 0.0)
            fixed_cost = float(selection.fixed_cost_usd)
        else:
            call_price = Price(
                selection.pricing_in_per_million,
                selection.pricing_out_per_million,
            )
        try:
            reservation = config.budget.reserve(
                _selection_budget_key(selection),
                est_input_tokens=est_input,
                max_output_tokens=max_tokens,
                price=call_price,
                fixed_cost_usd=fixed_cost,
            )
        except BudgetExceeded as exc:
            raise BridgeError(429, str(exc)) from exc
        started = time.perf_counter()
        try:
            if tool_choice is None:
                result = await asyncio.wait_for(
                    config.dynamic_completer(selection, messages, max_tokens, tools),
                    timeout=_selection_timeout(config, selection),
                )
            else:
                result = await asyncio.wait_for(
                    config.dynamic_completer(selection, messages, max_tokens, tools, tool_choice),
                    timeout=_selection_timeout(config, selection),
                )
        except Exception as exc:
            raise BridgeError(502, f"upstream failed: {type(exc).__name__}") from exc
        if not isinstance(result, dict):
            raise BridgeError(502, "upstream failed: invalid response")
        if selection.pricing_model == "fixed_subscription":
            _reconcile_budget(
                config, _selection_budget_key(selection), reservation, result, est_input
            )
            assert selection.included_input_tokens is not None
            assert selection.included_output_tokens is not None
            _validate_subscription_usage(
                result,
                selection.included_input_tokens,
                selection.included_output_tokens,
            )
        else:
            _reconcile_budget(
                config, _selection_budget_key(selection), reservation, result, est_input
            )
        return {
            "id": f"sahayak-bridge-{int(started * 1000)}",
            "object": "chat.completion",
            "created": int(started),
            "model": model_id,
            "choices": [
                {
                    "index": 0,
                    "message": result.get("message") or {"role": "assistant", "content": ""},
                    "finish_reason": result.get("finish_reason") or "stop",
                }
            ],
            "usage": result.get("usage") or {},
        }

    max_tokens = _clamp_tokens(payload.get("max_tokens"), config.max_output_tokens)
    est_input = _selection_estimate(messages, tools)
    try:
        reservation = config.budget.reserve(
            route.upstream_model,
            est_input_tokens=est_input,
            max_output_tokens=max_tokens,
        )
    except BudgetExceeded as exc:
        raise BridgeError(429, str(exc)) from exc
    started = time.perf_counter()
    try:
        if tool_choice is None:
            result = completer(route, messages, max_tokens, tools)
        else:
            result = completer(route, messages, max_tokens, tools, tool_choice)
    except Exception as exc:
        raise BridgeError(502, f"upstream failed: {type(exc).__name__}") from exc
    _reconcile_budget(config, route.upstream_model, reservation, result, est_input)
    return {
        "id": f"sahayak-bridge-{int(started * 1000)}",
        "object": "chat.completion",
        "created": int(started),
        "model": model_id,
        "choices": [
            {
                "index": 0,
                "message": result.get("message") or {"role": "assistant", "content": ""},
                "finish_reason": result.get("finish_reason") or "stop",
            }
        ],
        "usage": result.get("usage") or {},
    }


def handle_chat(
    payload: dict[str, Any], config: BridgeConfig, completer: Completer
) -> dict[str, Any]:
    """Run a synchronous legacy route; selections require authenticated async resolution."""
    if (
        payload.get("selection_id") is not None
        or payload.get("selection_version") is not None
        or payload.get("selection_config_hash") is not None
        or config.provider_selection_resolver is not None
    ):
        raise BridgeError(403, "provider selection requires authenticated async resolution")
    model_id = str(payload.get("model") or "")
    allowed = _visible_model_ids(config)
    route = MODELS.get(model_id) if model_id in allowed else None
    if route is None:
        raise BridgeError(400, f"unknown model {model_id!r}; allowed: {list(allowed)}")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BridgeError(400, "messages must be a non-empty list")

    tools = payload.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise BridgeError(400, "tools must be a list when present")
    tool_choice = payload.get("tool_choice")
    if tool_choice is not None and not isinstance(tool_choice, (str, dict)):
        raise BridgeError(400, "tool_choice must be a string or object when present")

    max_tokens = _clamp_tokens(payload.get("max_tokens"), config.max_output_tokens)
    est_input = max(
        1,
        sum(len(str(m.get("content") or "")) for m in messages) // 3
        + (len(json.dumps(tools)) // 3 if tools else 0),
    )
    try:
        reservation = config.budget.reserve(
            route.upstream_model,
            est_input_tokens=est_input,
            max_output_tokens=max_tokens,
        )
    except BudgetExceeded as exc:  # 429, before any transmission
        raise BridgeError(429, str(exc)) from exc
    started = time.perf_counter()
    try:
        if tool_choice is None:
            result = completer(route, messages, max_tokens, tools)
        else:
            result = completer(route, messages, max_tokens, tools, tool_choice)
    except Exception as exc:
        raise BridgeError(502, f"upstream failed: {type(exc).__name__}") from exc

    # QA fix: reconcile the un-estimated part (the tools schema is the usual
    # gap) so the ledger is honest even when the provider reports more input
    # than the estimate. The request already happened; the ledger catches up.
    usage = result.get("usage") or {}
    actual_input = int(usage.get("prompt_tokens", 0) or 0)
    if actual_input:
        config.budget.reconcile_input(
            route.upstream_model,
            reserved_input=est_input,
            actual_input=actual_input,
            reservation_id=reservation.reservation_id,
        )
    actual_output = int(usage.get("completion_tokens", 0) or 0)
    if actual_output > 0:
        config.budget.reconcile_output(
            route.upstream_model,
            reserved_output=reservation.output_tokens,
            actual_output=actual_output,
            reservation_id=reservation.reservation_id,
        )

    return {
        "id": f"sahayak-bridge-{int(started * 1000)}",
        "object": "chat.completion",
        "created": int(started),
        "model": model_id,
        "choices": [
            {
                "index": 0,
                "message": result.get("message") or {"role": "assistant", "content": ""},
                "finish_reason": result.get("finish_reason") or "stop",
            }
        ],
        "usage": result.get("usage") or {},
    }


def make_litellm_completer() -> Completer:
    """Real upstream: Sahayak's LiteLLM adapter, one attempt, no retries."""

    def _complete(
        route: ModelRoute,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        import litellm

        litellm.suppress_debug_info = True
        litellm.num_retries = 0

        kwargs: dict[str, Any] = {
            "model": f"{route.provider}/{route.upstream_model}",
            "messages": messages,
            "max_tokens": max_tokens,
            "num_retries": 0,
            "timeout": DEFAULT_TIMEOUT_SECONDS,
            "drop_params": True,
        }
        if route.api_key_env:
            key = os.environ.get(route.api_key_env, "").strip()
            if not key:
                raise RuntimeError(f"{route.api_key_env} not set")
            kwargs["api_key"] = key
        if route.base_url:
            kwargs["api_base"] = route.base_url
        if tools:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice

        response = litellm.completion(**kwargs)
        choice = response.choices[0]
        message = choice.message
        out_message: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            out_message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in tool_calls
            ]
        usage = getattr(response, "usage", None)
        return {
            "message": out_message,
            "finish_reason": getattr(choice, "finish_reason", None) or "stop",
            "usage": {
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
            },
        }

    return _complete


class BridgeHTTPServer(ThreadingHTTPServer):
    """Loopback server that refuses to share its port.

    ``http.server.HTTPServer`` sets ``allow_reuse_address = True``, which on
    Windows lets a second process bind the SAME port silently (SO_REUSEADDR)
    instead of failing. Two bridge processes then race for one port while each
    believes it is the listener. Binding must be exclusive and a failure fatal.
    """

    allow_reuse_address = False
    daemon_threads = True


@dataclass(slots=True)
class BridgeServer:
    """Threaded loopback server; one handler per request.

    Startup verifies the persisted ledger against the in-memory budget and
    refuses to serve when an optional ``expected_auth_id`` does not match the
    loaded ledger's auth_id.
    """

    config: BridgeConfig
    completer: Completer = field(default_factory=make_litellm_completer)
    expected_auth_id: str | None = None
    _server: BridgeHTTPServer | None = field(default=None, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _startup_logged: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._verify_startup()

    def _verify_startup(self) -> None:
        """Fail closed on stale auth binding, ledger drift, or log startup info."""
        budget = self.config.budget
        if self.expected_auth_id:
            actual = str(getattr(budget, "auth_id", "") or "")
            if not actual or not hmac.compare_digest(actual, self.expected_auth_id):
                raise BudgetExceeded(
                    "bridge authorization binding mismatch: loaded ledger auth_id "
                    "does not match expected_auth_id; refusing to serve"
                )
        verify_ledger = getattr(budget, "verify_ledger", None)
        if callable(verify_ledger):
            verify_ledger()
        if not self._startup_logged:
            print(
                "sahayak bridge startup "
                f"auth_id={getattr(budget, 'auth_id', '') or '<unbound>'} "
                f"max_requests={getattr(budget, 'max_requests', '?')} "
                f"max_input_tokens={getattr(budget, 'max_input_tokens', '?')} "
                f"max_output_tokens={getattr(budget, 'max_output_tokens', '?')} "
                f"max_cost_usd={getattr(budget, 'max_cost_usd', '?')} "
                f"ledger={getattr(budget, 'state_path', None)}",
                flush=True,
            )
            self._startup_logged = True

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        self._verify_startup()
        config = self.config
        completer = self.completer

        class Handler(BaseHTTPRequestHandler):
            server_version = "SahayakBridge/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:
                return  # never log requests: prompts may be private

            def _send(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path.rstrip("/") != "/v1/models":
                    self._send(404, {"error": {"message": "not found"}})
                    return
                auth = self.headers.get("Authorization", "")
                if not _token_ok(config.token, auth.removeprefix("Bearer ").strip()):
                    self._send(401, {"error": {"message": "unauthorized"}})
                    return
                self._send(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {"id": name, "object": "model", "owned_by": "sahayak"}
                            for name in _visible_model_ids(config)
                        ],
                    },
                )

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, {"error": {"message": "not found"}})
                    return
                auth = self.headers.get("Authorization", "")
                if not _token_ok(config.token, auth.removeprefix("Bearer ").strip()):
                    # Consume a bounded body before closing; unread POST data can
                    # make Windows reset the connection before the 401 is read.
                    try:
                        rejected_length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        rejected_length = 0
                    if 0 < rejected_length <= MAX_REQUEST_BYTES:
                        self.rfile.read(rejected_length)
                    self._send(401, {"error": {"message": "unauthorized"}})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    self._send(413, {"error": {"message": "request too large"}})
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._send(400, {"error": {"message": "invalid JSON"}})
                    return
                if os.environ.get("SAHAYAK_BRIDGE_DEBUG"):
                    import pathlib
                    import tempfile

                    (pathlib.Path(tempfile.gettempdir()) / "bridge_last_request.json").write_text(
                        json.dumps(
                            {
                                "path": self.path,
                                "stream": payload.get("stream"),
                                "keys": sorted(payload),
                            }
                        ),
                        encoding="utf-8",
                    )
                if not isinstance(payload, dict):
                    self._send(400, {"error": {"message": "body must be an object"}})
                    return
                try:
                    if config.provider_selection_resolver is not None:
                        self._send(200, asyncio.run(handle_chat_async(payload, config, completer)))
                    else:
                        self._send(200, handle_chat(payload, config, completer))
                except BridgeError as exc:
                    self._send(exc.status, {"error": {"message": exc.message}})

        return Handler

    def bind(self) -> BridgeHTTPServer:
        """Bind synchronously; a port conflict raises OSError in the caller."""
        self._verify_startup()
        server = BridgeHTTPServer((self.config.host, self.config.port), self.make_handler())
        self._server = server
        return server

    @property
    def server_address(self) -> tuple[str, int]:
        if self._server is None:
            raise RuntimeError("bridge server is not bound")
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> threading.Thread:
        """Bind in the calling thread, then serve on a daemon thread.

        ``bind()`` propagates OSError (port in use) before any thread exists,
        so callers cannot mistake a failed server for a running one.
        """
        server = self.bind()
        thread = threading.Thread(target=server.serve_forever, name="sahayak-bridge", daemon=True)
        self._thread = thread
        thread.start()
        return thread

    def close(self) -> None:
        server = self._server
        if server is None:
            return
        if self._thread is not None and self._thread.is_alive():
            server.shutdown()
        server.server_close()
        self._server = None
        self._thread = None

    def serve_forever(self) -> None:
        server = self.bind()
        try:
            server.serve_forever()
        finally:
            server.server_close()
            self._server = None


def _budget_from_env(token: str) -> RequestBudget:
    """Load the identical shared rolling budget; never mint a private fallback."""
    raw_ledger = os.environ.get("SAHAYAK_BRIDGE_LEDGER", "").strip()
    if not raw_ledger:
        raise SystemExit("SAHAYAK_BRIDGE_LEDGER must be set to the shared durable ledger")
    ledger = Path(raw_ledger).expanduser()
    if not ledger.is_absolute() or ledger.suffix.lower() != ".json":
        raise SystemExit("SAHAYAK_BRIDGE_LEDGER must be an absolute .json path")

    env_names = {
        "max_requests": "LLM_BUDGET_MAX_REQUESTS",
        "max_input_tokens": "LLM_BUDGET_MAX_INPUT_TOKENS",
        "max_output_tokens": "LLM_BUDGET_MAX_OUTPUT_TOKENS",
        "max_cost_usd": "LLM_BUDGET_MAX_COST_USD",
        "rolling_window_seconds": "LLM_BUDGET_ROLLING_WINDOW_SECONDS",
    }
    limits: dict[str, int | float] = {}
    for key, env_name in env_names.items():
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            raise SystemExit(f"{env_name} must be set for the shared bridge budget")
        try:
            limits[key] = (
                float(raw) if key in {"max_cost_usd", "rolling_window_seconds"} else int(raw)
            )
        except ValueError:
            raise SystemExit(f"{env_name} must be numeric") from None
    if (
        limits["max_requests"] < 1
        or limits["max_input_tokens"] < 1
        or limits["max_output_tokens"] < 1
        or limits["max_cost_usd"] <= 0
        or limits["rolling_window_seconds"] != 86_400
    ):
        raise SystemExit("shared bridge budget limits are invalid or not the approved 24h window")
    # Existing rolling auth is owner-approved and immutable. Reuse its auth_id
    # rather than manufacture a binding that cannot match the persisted marker.
    try:
        ledger_data = json.loads(ledger.read_text(encoding="utf-8"))
        marker_data = json.loads(ledger.with_suffix(".auth.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise SystemExit("shared rolling ledger and activation marker must already exist") from None
    auth_id = ledger_data.get("auth_id")
    if not isinstance(auth_id, str) or not auth_id or marker_data.get("auth_id") != auth_id:
        raise SystemExit("shared rolling ledger authorization binding is invalid")
    if ledger_data.get("rolling_window_seconds") != limits["rolling_window_seconds"]:
        raise SystemExit("shared rolling ledger window does not match configured limits")
    for name in ("max_requests", "max_input_tokens", "max_output_tokens", "max_cost_usd"):
        if marker_data.get(name) != limits[name]:
            raise SystemExit("shared rolling ledger caps do not match configured limits")
    return RequestBudget(
        max_requests=int(limits["max_requests"]),
        max_input_tokens=int(limits["max_input_tokens"]),
        max_output_tokens=int(limits["max_output_tokens"]),
        max_cost_usd=float(limits["max_cost_usd"]),
        deadline_seconds=0,
        prices=dict(PRICES),
        state_path=ledger,
        expected_auth_id=auth_id,
        rolling_window_seconds=float(limits["rolling_window_seconds"]),
    )


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args()
    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    if not token:
        raise SystemExit("SAHAYAK_BRIDGE_TOKEN must be set (loopback auth is mandatory)")
    config = BridgeConfig(
        token=token,
        port=args.port,
        # The child must share the app's durable accounting authorization exactly.
        budget=_budget_from_env(token),
        max_output_tokens=int(os.environ.get("LLM_BUDGET_MAX_OUTPUT_TOKENS", "0")),
    )
    bridge = BridgeServer(config)
    httpd = bridge.bind()  # bind FIRST: OSError propagates before any "up" banner
    print(f"sahayak bridge listening on http://{config.host}:{config.port}/v1", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
