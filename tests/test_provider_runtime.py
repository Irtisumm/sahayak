"""Tests for the explicit, budgeted provider runtime adapter."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from core.api_budget import PRICES, BudgetExceeded, Price, RequestBudget
from core.models.provider_registry import (
    PricingMetadata,
    ProviderConfig,
    ProviderConfigProtocol,
    canonical_config_hash,
)
from core.models.provider_runtime import (
    ProviderRuntime,
    ProviderRuntimeError,
    ProviderRuntimeRejected,
)

OWNER = "bedc87db-4bd1-4568-a86b-8fe36842a1fc"


def _pricing_metadata(model: str) -> PricingMetadata:
    price = PRICES.get(model, Price(0.0, 0.0))
    return PricingMetadata(
        price.input_per_m,
        price.output_per_m,
        "owner",
        datetime(2026, 1, 1, tzinfo=UTC),
    )


def _provider(
    *,
    status: str = "active",
    model: str = "gpt-4o-mini",
    auth_method: str = "secret_ref",
    secret_id: str | None = "vault://team/provider-key",
    concurrency: int = 2,
    timeout: float = 1.0,
) -> ProviderConfig:
    provider = ProviderConfig(
        id="provider-1",
        name="Primary",
        provider_type="llm",
        base_url="https://api.example.com/v1",
        model_id=model,
        auth_method=auth_method,  # type: ignore[arg-type]
        secret_id=secret_id,
        capabilities=("chat",),
        context_window=8192,
        max_output_tokens=1024,
        timeout_seconds=timeout,
        concurrency_limit=concurrency,
        pricing=_pricing_metadata(model),
        status=status,  # type: ignore[arg-type]
        config_hash="",
        version=2,
        validated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    return replace(provider, config_hash=canonical_config_hash(provider))


def _budget() -> RequestBudget:
    return RequestBudget(
        max_requests=5,
        max_input_tokens=10_000,
        max_output_tokens=5_000,
        max_cost_usd=10.0,
        deadline_seconds=60,
    )


class VaultStub:
    def __init__(self, value: str = "credential-never-log") -> None:
        self.value = value
        self.calls: list[tuple[str, str, str]] = []

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        self.calls.append((secret_id, owner_id, purpose))
        return self.value


async def test_uses_caller_budget_resolves_reference_and_calls_injected_adapter() -> None:
    vault = VaultStub()
    seen: list[tuple[ProviderConfigProtocol, list[dict[str, Any]], int, str | None]] = []

    async def completer(
        provider: ProviderConfigProtocol,
        messages: list[dict[str, Any]],
        max_tokens: int,
        api_key: str | None,
    ) -> dict[str, Any]:
        seen.append((provider, messages, max_tokens, api_key))
        return {"text": "hello", "usage": {"prompt_tokens": 2, "completion_tokens": 3}}

    budget = _budget()
    runtime = ProviderRuntime(vault=vault, completer=completer, estimate_input=lambda _m: 10)
    result = await runtime.complete(
        _provider(),
        [{"role": "user", "content": "hello"}],
        owner_id=OWNER,
        budget=budget,
        max_output_tokens=100,
    )

    assert result["text"] == "hello"
    assert budget.used_requests == 1
    assert vault.calls == [("team/provider-key", OWNER, "llm_provider")]
    assert seen[0][2:] == (100, "credential-never-log")


async def test_non_active_or_unvalidated_provider_is_rejected_before_call() -> None:
    calls = 0

    async def completer(*_args: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {}

    runtime = ProviderRuntime(vault=VaultStub(), completer=completer)
    for provider in (
        _provider(status="validated"),
        replace(_provider(status="active"), validated_at=None),
    ):
        with pytest.raises(ProviderRuntimeRejected):
            await runtime.complete(
                provider,
                [{"role": "user", "content": "hi"}],
                owner_id=OWNER,
                budget=_budget(),
                max_output_tokens=10,
            )
    assert calls == 0


async def test_reviewed_unlisted_model_uses_provider_pricing_in_shared_budget() -> None:
    calls = 0

    async def completer(*_args: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"text": "ok", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    budget = _budget()
    runtime = ProviderRuntime(vault=VaultStub(), completer=completer)
    provider = _provider(model="model-not-priced")
    provider = replace(
        provider,
        pricing=replace(
            provider.pricing,
            input_per_million_usd=0.20,
            output_per_million_usd=0.80,
        ),
    )
    provider = replace(provider, config_hash=canonical_config_hash(provider))

    await runtime.complete(
        provider,
        [{"role": "user", "content": "hi"}],
        owner_id=OWNER,
        budget=budget,
        max_output_tokens=10,
    )

    assert calls == 1
    assert budget.used_requests == 1
    assert budget.used_cost_usd == pytest.approx(1 / 1_000_000 * 0.20 + 1 / 1_000_000 * 0.80)


async def test_fixed_subscription_uses_fixed_fee_and_subscription_allowance() -> None:
    calls = 0

    async def completer(*_args: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"text": "ok", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    budget = _budget()
    runtime = ProviderRuntime(vault=VaultStub(), completer=completer)
    provider = _provider(model="subscription-model")
    provider = replace(
        provider,
        pricing=PricingMetadata(
            input_per_million_usd=None,
            output_per_million_usd=None,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
            accounting_model="fixed_subscription",
            fixed_cost_usd=7.25,
            included_input_tokens=125_000,
            included_output_tokens=12_500,
        ),
    )
    provider = replace(provider, config_hash=canonical_config_hash(provider))

    await runtime.complete(
        provider,
        [{"role": "user", "content": "hi"}],
        owner_id=OWNER,
        budget=budget,
        max_output_tokens=10,
    )

    assert calls == 1
    assert budget.used_requests == 1
    assert budget.used_cost_usd == pytest.approx(7.25)


async def test_invalid_secret_reference_and_missing_auth_are_rejected_safely() -> None:
    async def never_completes(*_args: Any) -> dict[str, Any]:
        return await _never()

    runtime = ProviderRuntime(vault=VaultStub(), completer=never_completes)
    with pytest.raises(ProviderRuntimeRejected):
        await runtime.complete(
            _provider(secret_id="raw-key"),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=_budget(),
            max_output_tokens=10,
        )
    with pytest.raises(ProviderRuntimeRejected):
        await runtime.complete(
            _provider(auth_method="secret_ref", secret_id=None),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=_budget(),
            max_output_tokens=10,
        )


async def _never() -> dict[str, Any]:
    raise AssertionError("completer must not be called")


async def test_failed_completion_spends_reservation_and_does_not_leak_error() -> None:
    secret = "credential-must-not-appear"

    async def completer(*_args: Any) -> dict[str, Any]:
        raise RuntimeError(secret)

    budget = _budget()
    runtime = ProviderRuntime(vault=VaultStub(secret), completer=completer)
    with pytest.raises(ProviderRuntimeError) as error:
        await runtime.complete(
            _provider(),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=budget,
            max_output_tokens=10,
        )
    assert secret not in str(error.value)
    assert budget.used_requests == 1


async def test_bounded_timeout_and_output_limit() -> None:
    async def slow(*_args: Any) -> dict[str, Any]:
        await asyncio.sleep(0.2)
        return {"text": "too late"}

    budget = _budget()
    runtime = ProviderRuntime(vault=VaultStub(), completer=slow)
    with pytest.raises(ProviderRuntimeError, match="timed out"):
        await runtime.complete(
            _provider(timeout=0.1),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=budget,
            max_output_tokens=10,
        )
    assert budget.used_requests == 1

    async def excessive(*_args: Any) -> dict[str, Any]:
        return {"usage": {"completion_tokens": 11}}

    runtime = ProviderRuntime(vault=VaultStub(), completer=excessive)
    with pytest.raises(ProviderRuntimeError, match="exceeded"):
        await runtime.complete(
            _provider(),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=_budget(),
            max_output_tokens=10,
        )


async def test_budget_failure_stops_before_completer_and_no_implicit_failover() -> None:
    calls: list[str] = []

    async def completer(*_args: Any) -> dict[str, Any]:
        calls.append("selected")
        return {}

    budget = RequestBudget(
        max_requests=0,
        max_input_tokens=100,
        max_output_tokens=100,
        max_cost_usd=1,
        deadline_seconds=30,
    )
    runtime = ProviderRuntime(vault=VaultStub(), completer=completer)
    with pytest.raises(BudgetExceeded):
        await runtime.complete(
            _provider(auth_method="none", secret_id=None),
            [{"role": "user", "content": "hi"}],
            owner_id=OWNER,
            budget=budget,
            max_output_tokens=10,
        )
    assert calls == []


async def test_concurrency_is_bounded() -> None:
    active = 0
    peak = 0

    async def completer(*_args: Any) -> dict[str, Any]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {}

    runtime = ProviderRuntime(vault=VaultStub(), completer=completer)
    provider = _provider(concurrency=1, auth_method="none", secret_id=None)
    await asyncio.gather(
        *(
            runtime.complete(
                provider,
                [{"role": "user", "content": "hi"}],
                owner_id=OWNER,
                budget=_budget(),
                max_output_tokens=10,
            )
            for _ in range(3)
        )
    )
    assert peak == 1
