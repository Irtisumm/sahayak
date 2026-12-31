"""Focused tests for unified active-provider selection in LLMClient."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from core.api_budget import PRICES, RequestBudget
from core.config import Settings
from core.models.llm_router import LLMClient, LLMUnavailable, PinnedSelection
from core.models.provider_registry import (
    PricingMetadata,
    ProviderConfig,
    ProviderConfigProtocol,
    canonical_config_hash,
)

PROVIDER_A_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
PROVIDER_B_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
OWNER_ID = uuid.UUID("bedc87db-4bd1-4568-a86b-8fe36842a1fc")


class MutableSelector:
    def __init__(self, selected_id: str | None) -> None:
        self.selected_id = selected_id
        self.selection_reads = 0
        self.requested_ids: list[str] = []
        self.providers: dict[str, ProviderConfig] = {}

    async def load_active_selection(self) -> str | None:
        self.selection_reads += 1
        return self.selected_id

    async def select_active(self, provider_id: str) -> ProviderConfigProtocol | None:
        self.requested_ids.append(provider_id)
        provider = self.providers.get(provider_id)
        if provider is None or provider.status != "active" or provider.validated_at is None:
            return None
        return provider


class StaticOwner:
    async def resolve_owner_id(self) -> uuid.UUID:
        return OWNER_ID


class FakeVault:
    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        return "synthetic-credential"


def _budget() -> RequestBudget:
    return RequestBudget(
        max_requests=10,
        max_input_tokens=10_000,
        max_output_tokens=2_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(PRICES),
    )


def _provider(provider_id: uuid.UUID, model_id: str, name: str) -> ProviderConfig:
    price = PRICES[model_id]
    candidate = ProviderConfig(
        id=str(provider_id),
        name=name,
        provider_type="llm",
        base_url="https://api.example.com/v1",
        model_id=model_id,
        auth_method="secret_ref",
        secret_id="vault://integration/provider-key",
        capabilities=("chat",),
        context_window=8192,
        max_output_tokens=128,
        timeout_seconds=2.0,
        concurrency_limit=2,
        pricing=PricingMetadata(
            price.input_per_m,
            price.output_per_m,
            "owner",
            datetime(2026, 1, 1, tzinfo=UTC),
        ),
        status="active",
        version=4,
        validated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    return replace(candidate, config_hash=canonical_config_hash(candidate))


def _client(
    selector: MutableSelector,
    *,
    budget: RequestBudget | None = None,
    completer: Any | None = None,
) -> LLMClient:
    async def default_completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        return {
            "text": provider.name,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    return LLMClient(
        Settings(_env_file=None, llm_mode="fake"),
        budget=budget or _budget(),
        provider_vault=FakeVault(),
        provider_completer=completer or default_completer,
        provider_selector=selector,
        owner_resolver=StaticOwner(),
    )


def _selector_with_providers() -> MutableSelector:
    selector = MutableSelector(str(PROVIDER_B_ID))
    selector.providers = {
        str(PROVIDER_A_ID): _provider(PROVIDER_A_ID, "gpt-4o-mini", "Provider A"),
        str(PROVIDER_B_ID): _provider(PROVIDER_B_ID, "gemini-3.5-flash-lite", "Provider B"),
    }
    return selector


async def test_selection_scope_pins_provider_across_calls_and_reloads_after_exit() -> None:
    selector = _selector_with_providers()
    client = _client(selector)

    async with client.selection_scope() as selection:
        assert selection == PinnedSelection(provider_id=str(PROVIDER_B_ID), source="active")
        assert client.current_selection == selection

        first = await client.complete("smart", [{"role": "user", "content": "task"}])
        selector.selected_id = str(PROVIDER_A_ID)
        second = await client.complete("smart", [{"role": "user", "content": "research"}])
        third = await client.complete("smart", [{"role": "user", "content": "coding"}])
        fourth = await client.complete("fast", [{"role": "user", "content": "auxiliary"}])

    assert (first.text, second.text, third.text, fourth.text) == (
        "Provider B",
        "Provider B",
        "Provider B",
        "Provider B",
    )
    assert selector.selection_reads == 1
    assert selector.requested_ids == [str(PROVIDER_B_ID)] * 4
    assert client.current_selection is None

    fourth = await client.complete("smart", [{"role": "user", "content": "new call"}])
    assert fourth.text == "Provider A"
    assert selector.selection_reads == 2


async def test_selection_scope_resets_after_exception_and_nested_scope_restores() -> None:
    selector = _selector_with_providers()
    client = _client(selector)

    with pytest.raises(RuntimeError, match="boom"):
        async with client.selection_scope() as outer:
            assert outer is not None
            assert client.current_selection == outer
            selector.selected_id = str(PROVIDER_A_ID)
            async with client.selection_scope() as inner:
                assert inner is not None
                assert inner.provider_id == str(PROVIDER_B_ID)
                assert client.current_selection == inner
            assert client.current_selection == outer
            raise RuntimeError("boom")

    assert client.current_selection is None
    assert selector.selection_reads == 1


async def test_explicit_mode_overrides_bypass_pinned_selection() -> None:
    selector = _selector_with_providers()
    client = _client(selector)

    async with client.selection_scope():
        fake = await client.complete(
            "fast", [{"role": "user", "content": "hi"}], mode_override="fake"
        )
        explicit = await client.complete(
            "fast",
            [{"role": "user", "content": "hi"}],
            mode_override=f"provider://{PROVIDER_A_ID}",
        )

    assert fake.text.startswith("[fake]")
    assert explicit.text == "Provider A"
    assert selector.requested_ids == [str(PROVIDER_A_ID)]
    assert selector.selection_reads == 1


async def test_no_pinned_selection_uses_legacy_route_without_selector_read() -> None:
    selector = MutableSelector(None)
    client = _client(selector)

    async with client.selection_scope() as selection:
        assert selection is None
        result = await client.complete("fast", [{"role": "user", "content": "hi"}])

    assert result.text.startswith("[fake]")
    assert selector.selection_reads == 1
    assert selector.requested_ids == []


async def test_invalid_persisted_selection_fails_closed() -> None:
    selector = MutableSelector("not-a-provider-id")
    client = _client(selector)

    with pytest.raises(LLMUnavailable, match="active provider selection is invalid"):
        async with client.selection_scope():
            pass

    assert client.current_selection is None


async def test_shared_budget_is_used_by_all_pinned_calls() -> None:
    selector = _selector_with_providers()
    budget = _budget()
    client = _client(selector, budget=budget)

    async with client.selection_scope():
        await client.complete("smart", [{"role": "user", "content": "task"}])
        await client.complete("smart", [{"role": "user", "content": "research"}])
        await client.complete("fast", [{"role": "user", "content": "auxiliary"}])

    assert budget.used_requests == 3
    assert budget.used_input_tokens == 6
    assert budget.used_output_tokens == 3
