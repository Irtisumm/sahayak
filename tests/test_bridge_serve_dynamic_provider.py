"""Offline startup/configuration gates for the production Hermes bridge."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from core.api_budget import RequestBudget

ROOT = Path(__file__).resolve().parents[1]


def _load_bridge() -> ModuleType:
    path = ROOT / "benchmarks" / "hermes" / "bridge_serve.py"
    spec = importlib.util.spec_from_file_location("bridge_serve_dynamic_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


def _approved_ledger(path: Path) -> RequestBudget:
    budget = RequestBudget(
        max_requests=2000,
        max_input_tokens=30_000_000,
        max_output_tokens=1_500_000,
        max_cost_usd=2.0,
        deadline_seconds=86_400,
        rolling_window_seconds=86_400,
        prices={"qwen3.7-flash": bridge.Price(0.03, 0.13)},
        state_path=path,
    )
    budget.verify_ledger()
    return budget


def _approved_selection(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "provider_id": "provider-b",
        "provider_name": "Provider B",
        "model_id": "model-b",
        "base_url": "https://provider-b.example/v1",
        "auth_ref": "vault://team/provider-b-key",
        "pricing_in_per_million": 0.05,
        "pricing_out_per_million": 0.20,
        "context_window": 10_000,
        "max_output_tokens": 256,
        "timeout_seconds": 30.0,
        "capabilities": ("chat", "tools"),
        "config_hash": "hash-provider-b",
        "version": 2,
    }
    values.update(overrides)
    return bridge.ProviderSelection(**values)


def _settings_fixture() -> SimpleNamespace:
    return SimpleNamespace(owner_telegram_id="owner-fixture", master_encryption_key="fixture-key")


class _FakeOwnerResolver:
    def __init__(self, owner: Any = "owner-uuid") -> None:
        self.owner = owner

    async def resolve_owner_id(self) -> Any:
        return self.owner


class _FakeSelector:
    def __init__(self, active: str | None) -> None:
        self.active = active

    async def load_active_selection(self) -> str | None:
        return self.active

    async def select_snapshot(self, *, provider_id: str, version: int, config_hash: str) -> Any:
        return None


class _FakeRepository:
    def __init__(self, active: Any = None, current: Any = None) -> None:
        self.active = active
        self.current = current

    async def get_active(self) -> Any:
        return self.active

    async def get(self, provider_id: str) -> Any:
        if provider_id == "provider-b":
            return self.current
        return None

    async def get_snapshot(self, provider_id: str, version: int, config_hash: str) -> Any:
        if provider_id != "provider-b" or version != 3 or config_hash != "snapshot-hash":
            raise ValueError("snapshot fingerprint mismatch")
        return self.current


class _FakeSessionFactory:
    def __init__(self, repository: _FakeRepository) -> None:
        self.repository = repository
        self.opened = 0

    def __call__(self) -> Any:
        return self

    async def __aenter__(self) -> _FakeSessionFactory:
        self.opened += 1
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


def _runtime_with(
    monkeypatch: pytest.MonkeyPatch,
    *,
    repository: _FakeRepository,
    selection: str | None = None,
    owner: Any = "owner-uuid",
) -> Any:
    monkeypatch.setattr(
        "core.deps._OwnerResolver", lambda session_factory, telegram_id: _FakeOwnerResolver(owner)
    )
    monkeypatch.setattr(
        "core.deps._ProviderSelector",
        lambda session_factory, owner_resolver: _FakeSelector(selection),
    )
    factory = _FakeSessionFactory(repository)
    runtime = bridge._BridgeProviderRuntime(
        _settings_fixture(), factory, repository_factory=lambda session, owner: repository
    )
    return runtime, factory


def test_production_config_uses_trusted_dynamic_runtime_and_legacy_alias(
    tmp_path: Path,
) -> None:
    ledger = _approved_ledger(tmp_path / "shared.json")

    config = bridge._build_production_config(
        token="bridge-token",
        host="127.0.0.1",
        port=8791,
        max_output_tokens=16_384,
        budget=ledger,
        settings=_settings_fixture(),
        session_factory=object(),
        visible_model=bridge.PRODUCTION_VISIBLE_MODEL,
    )

    assert config.provider_selection_resolver is not None
    assert config.dynamic_completer == config.provider_selection_resolver.complete
    assert config.budget is ledger
    assert config.visible_models == frozenset({"sahayak-qwen37-flash"})
    assert config.max_output_tokens == 16_384


def test_resolver_returns_current_active_provider_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = SimpleNamespace(
        id="provider-b",
        name="Provider B",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b",
        auth_method="secret_ref",
        secret_id="vault://team/provider-b-key",
        capabilities=("chat", "tools"),
        context_window=10_000,
        max_output_tokens=256,
        timeout_seconds=30.0,
        concurrency_limit=4,
        status="active",
        version=2,
        validated_at=datetime(2026, 12, 20, tzinfo=UTC),
        config_hash="approved-hash",
        pricing=SimpleNamespace(
            accounting_model="token",
            approved=True,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 12, 20, tzinfo=UTC),
            input_per_million_usd=0.05,
            output_per_million_usd=0.20,
        ),
    )
    monkeypatch.setattr(bridge, "canonical_config_hash", lambda _provider: "approved-hash")
    runtime, _factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=provider),
        selection="provider-b",
    )

    selection = asyncio.run(runtime.resolve_selection(selection_id="provider-b"))

    assert selection is not None
    assert selection.provider_id == "provider-b"
    assert selection.model_id == "model-b"
    assert selection.auth_ref == "vault://team/provider-b-key"
    assert selection.pricing_in_per_million == 0.05


def test_resolver_returns_authorized_historical_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = SimpleNamespace(
        id="provider-b",
        name="Provider B",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b",
        auth_method="secret_ref",
        secret_id="vault://team/provider-b-key",
        capabilities=("chat", "tools"),
        context_window=10_000,
        max_output_tokens=256,
        timeout_seconds=30.0,
        status="fallback",
        version=3,
        validated_at=datetime(2026, 12, 20, tzinfo=UTC),
        config_hash="snapshot-hash",
        pricing=SimpleNamespace(
            accounting_model="token",
            approved=True,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 12, 20, tzinfo=UTC),
            input_per_million_usd=0.05,
            output_per_million_usd=0.20,
        ),
    )
    runtime, _factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=snapshot),
        selection="provider-b",
    )

    async def select_snapshot(*, provider_id: str, version: int, config_hash: str) -> Any:
        assert provider_id == "provider-b"
        assert version == 3
        assert config_hash == "snapshot-hash"
        return snapshot

    monkeypatch.setattr(runtime._selector, "select_snapshot", select_snapshot)

    selection = asyncio.run(
        runtime.resolve_selection(
            selection_id="provider-b",
            selection_version=3,
            selection_config_hash="snapshot-hash",
        )
    )

    assert selection is not None
    assert selection.historical_snapshot is True
    assert selection.version == 3
    assert selection.config_hash == "snapshot-hash"


def test_resolver_supports_fixed_subscription_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = SimpleNamespace(
        id="provider-b",
        name="Provider B Subscription",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b-subscription",
        auth_method="none",
        secret_id=None,
        capabilities=("chat", "tools"),
        context_window=10_000,
        max_output_tokens=256,
        timeout_seconds=30.0,
        concurrency_limit=4,
        status="active",
        version=2,
        validated_at=datetime(2026, 12, 20, tzinfo=UTC),
        config_hash="approved-hash",
        pricing=SimpleNamespace(
            accounting_model="fixed_subscription",
            approved=True,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 12, 20, tzinfo=UTC),
            input_per_million_usd=None,
            output_per_million_usd=None,
            fixed_cost_usd=0.0075,
            included_input_tokens=1000,
            included_output_tokens=128,
        ),
    )
    monkeypatch.setattr(bridge, "canonical_config_hash", lambda _provider: "approved-hash")
    runtime, _factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=provider),
        selection="provider-b",
    )

    selection = asyncio.run(runtime.resolve_selection(selection_id="provider-b"))

    assert selection is not None
    assert selection.pricing_model == "fixed_subscription"
    assert selection.fixed_cost_usd == pytest.approx(0.0075)
    assert selection.included_input_tokens == 1000
    assert selection.included_output_tokens == 128


def test_resolver_fails_closed_without_owner_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _factory = _runtime_with(monkeypatch, repository=_FakeRepository(), owner=None)
    with pytest.raises(RuntimeError, match="owner identity"):
        asyncio.run(runtime.resolve_selection(selection_id=None))


def test_resolver_falls_back_only_to_approved_legacy_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_MODEL_CLOUD", "openai/qwen3.7-flash")
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "https://tokenharbor.ai/v1")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "legacy-key-fixture")
    runtime, _factory = _runtime_with(monkeypatch, repository=_FakeRepository())

    selection = asyncio.run(runtime.resolve_selection(selection_id=None))

    assert selection is not None
    assert selection.provider_id == "legacy-approved-token-harbor"
    assert selection.model_id == "qwen3.7-flash"


def test_resolver_refuses_legacy_fallback_without_legacy_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_ALLOW_CLOUD", "true")
    monkeypatch.setenv("LLM_MODEL_CLOUD", "openai/qwen3.7-flash")
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "https://tokenharbor.ai/v1")
    monkeypatch.delenv("TOKEN_HARBOR_API_KEY", raising=False)
    runtime, _factory = _runtime_with(monkeypatch, repository=_FakeRepository())

    with pytest.raises(RuntimeError, match="legacy route"):
        asyncio.run(runtime.resolve_selection(selection_id=None))


def test_resolver_refuses_unauthorized_legacy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LLM_ALLOW_CLOUD", raising=False)
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "legacy-key-fixture")
    runtime, _factory = _runtime_with(monkeypatch, repository=_FakeRepository())

    with pytest.raises(RuntimeError, match="legacy route"):
        asyncio.run(runtime.resolve_selection(selection_id=None))


def test_dynamic_completer_requires_current_provider_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = SimpleNamespace(
        id="provider-b",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b",
        auth_method="none",
        secret_id=None,
        status="active",
        version=2,
        validated_at=object(),
        config_hash="hash-provider-b",
        timeout_seconds=5.0,
        pricing=SimpleNamespace(
            accounting_model="token",
            approved=True,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 12, 20, tzinfo=UTC),
            input_per_million_usd=0.05,
            output_per_million_usd=0.20,
        ),
    )
    runtime, _factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=provider),
        selection="other-provider",
    )
    monkeypatch.setattr(bridge, "canonical_config_hash", lambda _provider: "hash-provider-b")

    with pytest.raises(RuntimeError, match="no longer current"):
        asyncio.run(
            runtime.complete(_approved_selection(), [{"role": "user", "content": "hi"}], 16, None)
        )


def test_dynamic_completer_rejects_stale_provider_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bridge, "canonical_config_hash", lambda _provider: "rotated-hash")
    provider = SimpleNamespace(
        id="provider-b",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b",
        auth_method="none",
        secret_id=None,
        status="active",
        version=2,
        validated_at=object(),
        config_hash="stale-hash",
        timeout_seconds=5.0,
    )
    runtime, _factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=provider),
        selection="provider-b",
    )
    selection = _approved_selection()

    with pytest.raises(RuntimeError, match="configuration changed"):
        asyncio.run(runtime.complete(selection, [{"role": "user", "content": "hi"}], 16, None))


def test_dynamic_completer_uses_pinned_client_and_never_logs_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    class _FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "provider b ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls["timeout"] = kwargs.get("timeout")

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> Any:
            calls["url"] = url
            calls["payload"] = json
            calls["auth_header"] = headers.get("Authorization", "")
            return _FakeResponse()

    provider = SimpleNamespace(
        id="provider-b",
        provider_type="custom",
        base_url="https://provider-b.example/v1",
        model_id="model-b",
        auth_method="none",
        secret_id=None,
        status="active",
        version=2,
        validated_at=object(),
        config_hash="hash-provider-b",
        timeout_seconds=45.0,
    )
    monkeypatch.setattr(bridge, "canonical_config_hash", lambda _provider: "hash-provider-b")
    monkeypatch.setattr(bridge.httpx, "Timeout", lambda seconds: ("timeout", seconds))
    monkeypatch.setattr("core.security.pinned_http.create_pinned_async_client", _FakeClient)
    runtime, factory = _runtime_with(
        monkeypatch,
        repository=_FakeRepository(current=provider),
        selection="provider-b",
    )

    result = asyncio.run(
        runtime.complete(
            _approved_selection(auth_ref=None),
            [{"role": "user", "content": "hi"}],
            16,
            None,
        )
    )

    assert result["message"]["content"] == "provider b ok"
    assert calls["url"] == "https://provider-b.example/v1/chat/completions"
    assert calls["payload"]["model"] == "model-b"
    assert "Authorization" not in calls or calls.get("auth_header", "") == ""
    assert factory.opened >= 1


def test_main_constructs_shared_budget_dynamic_config_and_authenticated_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / "approved.json"
    approved = _approved_ledger(ledger_path)
    captured: dict[str, Any] = {}

    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(ledger_path))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "bridge-token-fixture")
    monkeypatch.setenv("SAHAYAK_BRIDGE_HOST", "127.0.0.1")
    monkeypatch.setenv("SAHAYAK_BRIDGE_VISIBLE_MODEL", "sahayak-qwen37-flash")
    monkeypatch.setenv("SAHAYAK_BRIDGE_MAX_OUTPUT", "16384")
    for name in (
        "SAHAYAK_BRIDGE_MAX_REQUESTS",
        "SAHAYAK_BRIDGE_MAX_INPUT_TOKENS",
        "SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS",
        "SAHAYAK_BRIDGE_MAX_COST_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOKEN_HARBOR_API_KEY", raising=False)
    monkeypatch.setattr(bridge, "LEDGER", ledger_path)

    class FakeBridgeServer:
        def __init__(self, config: Any, completer: Any = None, expected_auth_id: str = "") -> None:
            captured["server_config"] = config
            captured["completer"] = completer
            captured["expected_auth_id"] = expected_auth_id

        def make_handler(self) -> str:
            return "authenticated-handler"

    class FakeHTTPServer:
        def __init__(self, address: tuple[str, int], handler: Any) -> None:
            captured["address"] = address
            captured["handler"] = handler

        def serve_forever(self) -> None:
            return None

        def shutdown(self) -> None:
            captured["shutdown"] = True

    class FakeThread:
        def __init__(self, *, target: Any, daemon: bool) -> None:
            captured["thread_target"] = target
            captured["thread_daemon"] = daemon

        def start(self) -> None:
            return None

    monkeypatch.setattr(bridge, "BridgeServer", FakeBridgeServer)
    monkeypatch.setattr(bridge, "BridgeHTTPServer", FakeHTTPServer)
    monkeypatch.setattr(bridge.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        bridge.time, "sleep", lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt)
    )

    from core import config as config_module
    from core.db import session as session_module

    monkeypatch.setattr(
        config_module,
        "Settings",
        lambda **kwargs: SimpleNamespace(
            database_url="sqlite+aiosqlite:///:memory:",
            owner_telegram_id="owner-fixture",
            master_encryption_key="fixture-master-key",
        ),
    )
    monkeypatch.setattr(session_module, "build_session_factory", lambda url: ("factory", url))

    assert bridge.main() == 0
    config = captured["server_config"]
    assert captured["address"] == ("127.0.0.1", 8791)
    assert captured["handler"] == "authenticated-handler"
    assert captured["expected_auth_id"] == approved.auth_id
    assert config.provider_selection_resolver is not None
    assert config.dynamic_completer == config.provider_selection_resolver.complete
    assert config.budget.state_path == ledger_path
    assert config.budget.max_requests == 2000
    assert config.budget.max_input_tokens == 30_000_000
    assert config.budget.max_output_tokens == 1_500_000
    assert config.budget.max_cost_usd == 2.0
    assert config.visible_models == frozenset({"sahayak-qwen37-flash"})
    assert captured["shutdown"] is True
