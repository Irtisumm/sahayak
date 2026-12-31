"""Focused tests for dynamic provider selection in the Sahayak Model Bridge."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from core.api_budget import Price, RequestBudget
from core.model_bridge import (
    BridgeConfig,
    BridgeError,
    BridgeServer,
    ProviderSelection,
    _budget_from_env,
    handle_chat_async,
)


def _budget(tmp_path: Path, *, max_requests: int = 10, max_cost_usd: float = 0.01) -> RequestBudget:
    return RequestBudget(
        max_requests=max_requests,
        max_input_tokens=50_000,
        max_output_tokens=5_000,
        max_cost_usd=max_cost_usd,
        deadline_seconds=120.0,
        prices={
            "qwen3.7-flash": Price(0.03, 0.13),
            "dynamic-model": Price(0.02, 0.08),
        },
        state_path=tmp_path / "shared.json",
    )


def _selection(**overrides: Any) -> ProviderSelection:
    values: dict[str, Any] = {
        "provider_id": "selection-1",
        "provider_name": "Dynamic",
        "model_id": "dynamic-model",
        "base_url": "https://provider.example/v1",
        "auth_ref": "vault://provider-1/key",
        "pricing_in_per_million": 0.02,
        "pricing_out_per_million": 0.08,
        "context_window": 10_000,
        "max_output_tokens": 128,
        "timeout_seconds": 30.0,
        "capabilities": ("tools",),
        "config_hash": "hash-1",
        "version": 1,
    }
    values.update(overrides)
    return ProviderSelection(**values)


class _Resolver:
    def __init__(self, selection: ProviderSelection | None) -> None:
        self.selection = selection
        self.calls: list[str | None] = []

    async def resolve_selection(
        self,
        *,
        selection_id: str | None,
        selection_version: int | None = None,
        selection_config_hash: str | None = None,
    ) -> ProviderSelection | None:
        self.calls.append(selection_id)
        return self.selection


class _DynamicCompleter:
    def __init__(self) -> None:
        self.calls: list[tuple[ProviderSelection, int, list[dict[str, Any]] | None]] = []

    async def __call__(
        self,
        selection: ProviderSelection,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        self.calls.append((selection, max_tokens, tools))
        return {
            "message": {"role": "assistant", "content": "dynamic ok"},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }


def _config(tmp_path: Path, resolver: _Resolver, completer: _DynamicCompleter) -> BridgeConfig:
    return BridgeConfig(
        token="test-token",
        max_output_tokens=64,
        budget=_budget(tmp_path),
        provider_selection_resolver=resolver,
        dynamic_completer=completer,
    )


async def test_dynamic_selection_uses_same_budget_and_no_legacy_route(tmp_path: Path) -> None:
    resolver = _Resolver(_selection())
    completer = _DynamicCompleter()
    config = _config(tmp_path, resolver, completer)
    legacy_calls: list[Any] = []

    def legacy(route: Any, messages: Any, max_tokens: int, tools: Any) -> dict[str, Any]:
        legacy_calls.append(route)
        return {"message": {"role": "assistant", "content": "legacy"}}

    result = await handle_chat_async(
        {
            "model": "sahayak-qwen37-flash",
            "selection_id": "selection-1",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 999,
        },
        config,
        legacy,
    )

    assert result["choices"][0]["message"]["content"] == "dynamic ok"
    assert resolver.calls == ["selection-1"]
    assert completer.calls[0][1] == 64
    assert legacy_calls == []
    assert config.budget.used_requests == 1


async def test_unresolved_selection_fails_closed_without_legacy_fallback(tmp_path: Path) -> None:
    resolver = _Resolver(None)
    completer = _DynamicCompleter()
    config = _config(tmp_path, resolver, completer)

    with pytest.raises(BridgeError) as exc:
        await handle_chat_async(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "missing",
                "messages": [{"role": "user", "content": "hi"}],
            },
            config,
            lambda *args: {"message": {"role": "assistant", "content": "legacy"}},
        )

    assert exc.value.status == 403
    assert completer.calls == []
    assert config.budget.used_requests == 0


async def test_fixed_subscription_uses_shared_budget_and_enforces_token_allowances(
    tmp_path: Path,
) -> None:
    subscription = _selection(
        pricing_in_per_million=0.0,
        pricing_out_per_million=0.0,
        pricing_model="fixed_subscription",
        fixed_cost_usd=0.0075,
        included_input_tokens=1000,
        included_output_tokens=32,
    )
    resolver = _Resolver(subscription)

    class SubscriptionCompleter(_DynamicCompleter):
        async def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((subscription, 8, None))
            return {
                "message": {"role": "assistant", "content": "subscription ok"},
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }

    completer = SubscriptionCompleter()
    budget = _budget(tmp_path)
    config = BridgeConfig(
        token="SI_SECRET_TOKEN_BF4TZFTR",
        max_output_tokens=16,
        budget=budget,
        provider_selection_resolver=resolver,
        dynamic_completer=completer,
    )
    result = await handle_chat_async(
        {
            "model": "sahayak-qwen37-flash",
            "selection_id": "selection-1",
            "messages": [{"role": "user", "content": "brief"}],
            "max_tokens": 8,
        },
        config,
        lambda *_args: pytest.fail("legacy route must not be used"),
    )
    assert result["choices"][0]["message"]["content"] == "subscription ok"
    assert budget.used_requests == 1
    assert budget.used_cost_usd == pytest.approx(0.0075)

    over_limit = _selection(
        pricing_in_per_million=0.0,
        pricing_out_per_million=0.0,
        pricing_model="fixed_subscription",
        fixed_cost_usd=0.0075,
        included_input_tokens=1000,
        included_output_tokens=4,
    )
    with pytest.raises(BridgeError, match="subscription token allowance"):
        await handle_chat_async(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "selection-1",
                "messages": [{"role": "user", "content": "brief"}],
                "max_tokens": 8,
            },
            BridgeConfig(
                token="SI_SECRET_TOKEN_BF4TZFTR",
                max_output_tokens=16,
                budget=_budget(tmp_path / "other"),
                provider_selection_resolver=_Resolver(over_limit),
                dynamic_completer=completer,
            ),
            lambda *_args: pytest.fail("legacy route must not be used"),
        )


async def test_fixed_subscription_usage_overrun_is_rejected(tmp_path: Path) -> None:
    subscription = _selection(
        pricing_in_per_million=0.0,
        pricing_out_per_million=0.0,
        pricing_model="fixed_subscription",
        fixed_cost_usd=0.5,
        included_input_tokens=1000,
        included_output_tokens=16,
    )

    class OveruseCompleter(_DynamicCompleter):
        async def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "message": {"role": "assistant", "content": "overuse"},
                "usage": {"prompt_tokens": 2, "completion_tokens": 17},
            }

    with pytest.raises(BridgeError, match="subscription usage exceeded"):
        await handle_chat_async(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "selection-1",
                "messages": [{"role": "user", "content": "brief"}],
                "max_tokens": 8,
            },
            BridgeConfig(
                token="SI_SECRET_TOKEN_BF4TZFTR",
                max_output_tokens=16,
                budget=_budget(tmp_path, max_cost_usd=10.0),
                provider_selection_resolver=_Resolver(subscription),
                dynamic_completer=OveruseCompleter(),
            ),
            lambda *_args: pytest.fail("legacy route must not be used"),
        )


async def test_selection_id_without_resolver_is_rejected(tmp_path: Path) -> None:
    config = BridgeConfig(
        token="test-token",
        max_output_tokens=64,
        budget=_budget(tmp_path),
    )

    with pytest.raises(BridgeError) as exc:
        await handle_chat_async(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "selection-1",
                "messages": [{"role": "user", "content": "hi"}],
            },
            config,
            lambda *args: {"message": {"role": "assistant", "content": "legacy"}},
        )

    assert exc.value.status == 403


async def test_dynamic_selection_rejects_credential_bearing_base_url(tmp_path: Path) -> None:
    resolver = _Resolver(_selection(base_url="https://user:secret@provider.example/v1"))
    completer = _DynamicCompleter()
    config = _config(tmp_path, resolver, completer)

    with pytest.raises(BridgeError) as exc:
        await handle_chat_async(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "selection-1",
                "messages": [{"role": "user", "content": "hi"}],
            },
            config,
            lambda *args: {"message": {"role": "assistant", "content": "legacy"}},
        )

    assert exc.value.status == 403
    assert completer.calls == []


def test_http_dynamic_selection_requires_bearer_before_resolution(tmp_path: Path) -> None:
    resolver = _Resolver(_selection())
    completer = _DynamicCompleter()
    config = _config(tmp_path, resolver, completer)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), BridgeServer(config, lambda *args: {}).make_handler()
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    try:
        body = json.dumps(
            {
                "model": "sahayak-qwen37-flash",
                "selection_id": "selection-1",
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request, timeout=10)
        assert exc.value.code == 401
        assert resolver.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_shared_budget_env_uses_one_durable_ledger_and_expected_auth_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "shared.json"
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(ledger))
    monkeypatch.setenv("LLM_BUDGET_MAX_REQUESTS", "2000")
    monkeypatch.setenv("LLM_BUDGET_MAX_INPUT_TOKENS", "30000000")
    monkeypatch.setenv("LLM_BUDGET_MAX_OUTPUT_TOKENS", "1500000")
    monkeypatch.setenv("LLM_BUDGET_MAX_COST_USD", "2")
    monkeypatch.setenv("LLM_BUDGET_ROLLING_WINDOW_SECONDS", "86400")
    approved = RequestBudget(
        max_requests=2000,
        max_input_tokens=30_000_000,
        max_output_tokens=1_500_000,
        max_cost_usd=2.0,
        deadline_seconds=0,
        rolling_window_seconds=86_400,
        prices={
            "qwen3.7-flash": Price(0.03, 0.13),
            "dynamic-model": Price(0.02, 0.08),
        },
        state_path=ledger,
    )
    approved.verify_ledger()
    auth_id = approved.auth_id

    budget = _budget_from_env("bridge-token")

    assert budget.state_path == ledger
    assert budget.max_requests == 2000
    assert budget.max_input_tokens == 30_000_000
    assert budget.max_output_tokens == 1_500_000
    assert budget.max_cost_usd == 2.0
    assert budget.rolling_window_seconds == 86_400.0
    assert budget.expected_auth_id == auth_id


def test_shared_budget_env_fails_closed_without_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAHAYAK_BRIDGE_LEDGER", raising=False)
    monkeypatch.setenv("LLM_BUDGET_MAX_REQUESTS", "2000")
    monkeypatch.setenv("LLM_BUDGET_MAX_INPUT_TOKENS", "30000000")
    monkeypatch.setenv("LLM_BUDGET_MAX_OUTPUT_TOKENS", "1500000")
    monkeypatch.setenv("LLM_BUDGET_MAX_COST_USD", "2")
    monkeypatch.setenv("LLM_BUDGET_ROLLING_WINDOW_SECONDS", "86400")

    with pytest.raises(SystemExit, match="SAHAYAK_BRIDGE_LEDGER"):
        _budget_from_env("bridge-token")
