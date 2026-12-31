"""Bounded, budgeted runtime adapter for an explicitly selected provider.

This module deliberately has no network implementation. Callers must inject a
completer, a secret vault, and the same request budget used by their caller.
"""

from __future__ import annotations

import asyncio
import hmac
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from core.api_budget import Price, RequestBudget, default_estimate
from core.models.provider_registry import ProviderConfigProtocol, canonical_config_hash

MAX_RUNTIME_TIMEOUT_SECONDS = 120.0
MAX_RUNTIME_OUTPUT_TOKENS = 64_000
MAX_RUNTIME_CONCURRENCY = 128
_SECRET_PURPOSE = "llm_provider"


class ProviderRuntimeError(RuntimeError):
    """Base error raised when a provider invocation is refused or fails."""


class ProviderRuntimeRejected(ProviderRuntimeError):
    """Provider config or invocation was rejected before completion."""


class SecretResolver(Protocol):
    """Owner-scoped secret resolver compatible with ``SecretVault``."""

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str: ...


ProviderCompleter = Callable[
    [ProviderConfigProtocol, list[dict[str, Any]], int, str | None],
    Awaitable[dict[str, Any]],
]


class ProviderRuntime:
    """Invoke one selected active provider through injected dependencies only."""

    def __init__(
        self,
        *,
        vault: SecretResolver,
        completer: ProviderCompleter,
        estimate_input: Callable[[list[dict[str, Any]]], int] = default_estimate,
    ) -> None:
        self._vault = vault
        self._completer = completer
        self._estimate_input = estimate_input
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._semaphore_limits: dict[str, int] = {}

    async def complete(
        self,
        provider: ProviderConfigProtocol,
        messages: Sequence[Mapping[str, Any]],
        *,
        owner_id: str,
        budget: RequestBudget,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        """Complete with the requested provider, without fallback or retry.

        The caller owns and supplies ``budget`` on every invocation. Reservation
        occurs immediately before calling the injected completer; a failed call
        still consumes its request slot by the budget's contract.
        """
        self._validate_provider(provider)
        if not owner_id or not owner_id.strip():
            raise ProviderRuntimeRejected("provider owner is required")
        if not isinstance(max_output_tokens, int) or isinstance(max_output_tokens, bool):
            raise ProviderRuntimeRejected("output token limit must be an integer")
        output_limit = min(
            max_output_tokens,
            provider.max_output_tokens,
            MAX_RUNTIME_OUTPUT_TOKENS,
        )
        if output_limit < 1:
            raise ProviderRuntimeRejected("output token limit is outside supported bounds")

        model = provider.model_id
        pricing = provider.pricing
        if (
            not pricing.approved
            or not pricing.reviewed_by.strip()
            or pricing.reviewed_at.tzinfo is None
        ):
            raise ProviderRuntimeRejected("provider pricing metadata is incomplete")
        if pricing.accounting_model == "token":
            if (
                pricing.input_per_million_usd is None
                or pricing.output_per_million_usd is None
                or isinstance(pricing.input_per_million_usd, bool)
                or not math.isfinite(pricing.input_per_million_usd)
                or isinstance(pricing.output_per_million_usd, bool)
                or not math.isfinite(pricing.output_per_million_usd)
                or pricing.input_per_million_usd < 0
                or pricing.output_per_million_usd < 0
            ):
                raise ProviderRuntimeRejected("provider token pricing metadata is invalid")
            call_price: Price | None = Price(
                pricing.input_per_million_usd, pricing.output_per_million_usd
            )
            fixed_cost = 0.0
        elif pricing.accounting_model == "fixed_subscription":
            if (
                pricing.fixed_cost_usd is None
                or not math.isfinite(pricing.fixed_cost_usd)
                or pricing.fixed_cost_usd <= 0
                or pricing.included_input_tokens is None
                or isinstance(pricing.included_input_tokens, bool)
                or not isinstance(pricing.included_input_tokens, int)
                or pricing.included_output_tokens is None
                or isinstance(pricing.included_output_tokens, bool)
                or not isinstance(pricing.included_output_tokens, int)
                or pricing.included_input_tokens < 0
                or pricing.included_output_tokens < 1
            ):
                raise ProviderRuntimeRejected("provider subscription pricing metadata is invalid")
            call_price = Price(0.0, 0.0)
            fixed_cost = float(pricing.fixed_cost_usd)
        else:
            raise ProviderRuntimeRejected("provider pricing accounting model is unsupported")

        request_messages = [dict(message) for message in messages]
        estimate = self._estimate_input(request_messages)
        if not isinstance(estimate, int) or isinstance(estimate, bool) or estimate < 0:
            raise ProviderRuntimeRejected("input token estimate is invalid")
        if estimate + output_limit > provider.context_window:
            raise ProviderRuntimeRejected("request exceeds provider context window")
        if pricing.accounting_model == "fixed_subscription":
            assert pricing.included_input_tokens is not None
            assert pricing.included_output_tokens is not None
            if (
                estimate > pricing.included_input_tokens
                or output_limit > pricing.included_output_tokens
            ):
                raise ProviderRuntimeRejected("request exceeds subscription token allowance")
        semaphore = self._semaphore_for(provider)
        timeout = min(float(provider.timeout_seconds), MAX_RUNTIME_TIMEOUT_SECONDS)
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
        except TimeoutError:
            raise ProviderRuntimeError("provider concurrency wait timed out") from None

        try:
            try:
                api_key = await asyncio.wait_for(
                    self._resolve_key(provider, owner_id), timeout=timeout
                )
            except TimeoutError:
                raise ProviderRuntimeError("provider credential resolution timed out") from None
            reservation = budget.reserve(
                model,
                est_input_tokens=estimate,
                max_output_tokens=output_limit,
                price=call_price,
                fixed_cost_usd=fixed_cost,
            )
            try:
                result = await asyncio.wait_for(
                    self._completer(provider, request_messages, output_limit, api_key),
                    timeout=timeout,
                )
            except TimeoutError:
                raise ProviderRuntimeError("provider completion timed out") from None
            except Exception:
                # Never forward exception text: a remote adapter may echo auth data.
                raise ProviderRuntimeError("provider completion failed") from None
            if not isinstance(result, dict):
                raise ProviderRuntimeError("provider returned an invalid response")
            if pricing.accounting_model == "token":
                self._reconcile_usage(
                    budget, model, result, estimate, output_limit, reservation.reservation_id
                )
            else:
                assert pricing.included_input_tokens is not None
                assert pricing.included_output_tokens is not None
                self._reconcile_subscription_usage(
                    result,
                    pricing.included_input_tokens,
                    pricing.included_output_tokens,
                )
            return result
        finally:
            semaphore.release()

    @staticmethod
    def _validate_provider(provider: ProviderConfigProtocol) -> None:
        if provider.status != "active" or provider.validated_at is None:
            raise ProviderRuntimeRejected("provider must be active and validated")
        current_hash = canonical_config_hash(provider)
        if not hmac.compare_digest(provider.config_hash, current_hash):
            raise ProviderRuntimeRejected("provider configuration hash is stale")
        if provider.version < 1:
            raise ProviderRuntimeRejected("provider config is not a validated registry record")
        if not 0.1 <= float(provider.timeout_seconds) <= MAX_RUNTIME_TIMEOUT_SECONDS:
            raise ProviderRuntimeRejected("provider timeout is outside supported bounds")
        if not 1 <= provider.concurrency_limit <= MAX_RUNTIME_CONCURRENCY:
            raise ProviderRuntimeRejected("provider concurrency limit is outside supported bounds")

    @staticmethod
    def _reconcile_subscription_usage(
        result: dict[str, Any],
        included_input: int,
        included_output: int,
    ) -> None:
        usage = result.get("usage")
        if usage is None:
            return
        if not isinstance(usage, Mapping):
            raise ProviderRuntimeError("provider returned invalid usage metadata")
        actual_input = usage.get("prompt_tokens")
        actual_output = usage.get("completion_tokens")
        if actual_input is not None and (
            not isinstance(actual_input, int)
            or isinstance(actual_input, bool)
            or actual_input < 0
            or actual_input > included_input
        ):
            raise ProviderRuntimeError("provider subscription input usage exceeded allowance")
        if actual_output is not None and (
            not isinstance(actual_output, int)
            or isinstance(actual_output, bool)
            or actual_output < 0
            or actual_output > included_output
        ):
            raise ProviderRuntimeError("provider subscription output usage exceeded allowance")

    @staticmethod
    def _reconcile_usage(
        budget: RequestBudget,
        model: str,
        result: dict[str, Any],
        reserved_input: int,
        reserved_output: int,
        reservation_id: str,
    ) -> None:
        usage = result.get("usage")
        if usage is None:
            return
        if not isinstance(usage, Mapping):
            raise ProviderRuntimeError("provider returned invalid usage metadata")
        actual_input = usage.get("prompt_tokens")
        actual_output = usage.get("completion_tokens")
        if actual_input is not None:
            if (
                not isinstance(actual_input, int)
                or isinstance(actual_input, bool)
                or actual_input < 0
            ):
                raise ProviderRuntimeError("provider returned invalid input token usage")
            budget.reconcile_input(
                model,
                reserved_input=reserved_input,
                actual_input=actual_input,
                reservation_id=reservation_id,
            )
        if actual_output is not None:
            if (
                not isinstance(actual_output, int)
                or isinstance(actual_output, bool)
                or actual_output < 0
                or actual_output > reserved_output
            ):
                raise ProviderRuntimeError("provider output exceeded the reserved token limit")
            budget.reconcile_output(
                model,
                reserved_output=reserved_output,
                actual_output=actual_output,
                reservation_id=reservation_id,
            )

    def _semaphore_for(self, provider: ProviderConfigProtocol) -> asyncio.Semaphore:
        limit = min(provider.concurrency_limit, MAX_RUNTIME_CONCURRENCY)
        semaphore = self._semaphores.get(provider.id)
        current_limit = self._semaphore_limits.get(provider.id)
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
            self._semaphores[provider.id] = semaphore
            self._semaphore_limits[provider.id] = limit
        elif current_limit != limit:
            # Replacing a live semaphore could overrun the newly configured cap.
            raise ProviderRuntimeRejected("provider concurrency limit changed after runtime setup")
        return semaphore

    async def _resolve_key(self, provider: ProviderConfigProtocol, owner_id: str) -> str | None:
        if provider.auth_method == "none":
            if provider.secret_id is not None:
                raise ProviderRuntimeRejected("unauthenticated provider has a secret reference")
            return None
        if provider.auth_method != "secret_ref" or not provider.secret_id:
            raise ProviderRuntimeRejected("provider authentication reference is invalid")
        scheme, separator, secret_id = provider.secret_id.partition("://")
        if not separator or scheme not in {"secret", "vault"} or not secret_id:
            raise ProviderRuntimeRejected("provider secret reference is invalid")
        try:
            return await self._vault.resolve(secret_id, owner_id, _SECRET_PURPOSE)
        except Exception:
            # Secret resolver exceptions must not expose credential material.
            raise ProviderRuntimeError("provider credential could not be resolved") from None
