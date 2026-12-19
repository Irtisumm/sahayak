"""Offline Phase 6 cloud-inference gates: Token Harbor normal chat + Hermes bridge.

Mock-only: no network, no provider calls, no real credentials. Verifies:
- ``auto`` mode prefers explicitly authorized Token Harbor cloud via LiteLLM
  and never probes/falls back to local Ollama;
- the allow-cloud gate, per-provider key isolation, and error/repr redaction;
- one reservation per outbound attempt, no LiteLLM internal retries, and
  reconciliation with the reservation id;
- the Hermes bridge exposes exactly ``sahayak-qwen37-flash`` -> Token Harbor
  ``qwen3.7-flash`` with the scoped worker token only;
- cloud runtime env examples are placeholder-only, Token Harbor-first, and do
  not require host-gateway.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from core.api_budget import BudgetExceeded, Price, RequestBudget
from core.config import Settings
from core.model_bridge import (
    MODELS,
    BridgeConfig,
    BridgeError,
    _visible_model_ids,
    handle_chat,
    make_litellm_completer,
)
from core.models import llm_router

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bridge_serve: Any = _load(
    "sahayak_phase06_cloud_inference_bridge_serve",
    ROOT / "benchmarks" / "hermes" / "bridge_serve.py",
)

TOKEN_HARBOR_KEY = "thk_synthetic_token_harbor_key"
TOKEN_HARBOR_BASE = "https://tokenharbor.ai/v1"
TOKEN_HARBOR_MODEL = "openai/qwen3.7-flash"
HERMES_MODEL = "sahayak-qwen37-flash"


def _budget(max_requests: int = 10) -> RequestBudget:
    return RequestBudget(
        max_requests=max_requests,
        max_input_tokens=100_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={
            "qwen3.7-flash": Price(0.03, 0.13),
            "gpt-4o-mini": Price(0.15, 0.6),
            "gemini-3.5-flash-lite": Price(0.1, 0.4),
        },
    )


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "llm_mode": "auto",
        "llm_model_cloud": TOKEN_HARBOR_MODEL,
        "llm_cloud_base_url": TOKEN_HARBOR_BASE,
        "llm_cloud_api_key": TOKEN_HARBOR_KEY,
        "llm_allow_cloud": True,
        "llm_max_output_tokens": 256,
        "llm_timeout_seconds": 31.0,
        "llm_max_retries": 0,
        "openrouter_api_key": "",
    }
    values.update(overrides)
    return Settings(**values)


class _Msg:
    content = "ok"


class _Choice:
    def __init__(self) -> None:
        self.message = _Msg()


class _Usage:
    prompt_tokens = 11
    completion_tokens = 5


class _Resp:
    def __init__(self) -> None:
        self.choices = [_Choice()]
        self.usage = _Usage()
        self.model = TOKEN_HARBOR_MODEL


def _mock_litellm(
    monkeypatch: pytest.MonkeyPatch, *, fail: Exception | None = None
) -> list[dict[str, Any]]:
    import litellm

    calls: list[dict[str, Any]] = []

    async def _fake(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        if fail is not None:
            raise fail
        return _Resp()

    monkeypatch.setattr(litellm, "acompletion", _fake)
    return calls


async def test_auto_mode_uses_token_harbor_without_local_ollama(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_litellm(monkeypatch)
    budget = _budget()
    client = llm_router.LLMClient(_settings(), budget=budget)

    async def _no_local() -> bool:
        raise AssertionError("auto mode must not probe local Ollama when cloud is configured")

    monkeypatch.setattr(client, "_local_available", _no_local)
    result = await client.complete("smart", [{"role": "user", "content": "hi"}])

    assert result.text == "ok"
    assert result.model == TOKEN_HARBOR_MODEL
    assert len(calls) == 1
    call = calls[0]
    assert call["model"] == "openai/qwen3.7-flash"
    assert call["api_base"] == "https://tokenharbor.ai/v1"
    assert call["api_key"] == TOKEN_HARBOR_KEY
    assert call["num_retries"] == 0
    assert call["max_tokens"] == 256
    assert call["timeout"] == 31.0
    assert budget.used_requests == 1
    assert budget.used_input_tokens == 11
    assert budget.used_output_tokens == 5


async def test_cloud_failure_never_silently_falls_back_to_local_ollama(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_litellm(monkeypatch, fail=RuntimeError("provider down"))
    budget = _budget()
    client = llm_router.LLMClient(_settings(llm_max_retries=0), budget=budget)

    async def _no_local() -> bool:
        raise AssertionError("cloud failure must not probe/fall back to local Ollama")

    monkeypatch.setattr(client, "_local_available", _no_local)
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert len(calls) == 1
    assert budget.used_requests == 1


async def test_retries_reserve_each_attempt_and_litellm_internal_retries_are_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_litellm(monkeypatch, fail=RuntimeError("provider down"))
    budget = _budget(max_requests=2)
    client = llm_router.LLMClient(_settings(llm_max_retries=1), budget=budget)

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(llm_router.asyncio, "sleep", _no_sleep)
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert len(calls) == 2
    assert all(call["num_retries"] == 0 for call in calls)
    assert budget.used_requests == 2

    with pytest.raises(BudgetExceeded):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert len(calls) == 2


async def test_auto_without_authorization_never_transmits_or_uses_legacy_openrouter_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_litellm(monkeypatch)
    client = llm_router.LLMClient(
        _settings(llm_cloud_api_key="", openrouter_api_key="or-legacy-key"),
        budget=_budget(max_requests=1),
    )

    async def _local_down() -> bool:
        return False

    monkeypatch.setattr(client, "_local_available", _local_down)
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert calls == []
    assert client._cloud_configured() is False


def test_explicit_cloud_mode_is_denied_without_allow_cloud() -> None:
    client = llm_router.LLMClient(
        _settings(llm_mode="cloud", llm_allow_cloud=False), budget=_budget(max_requests=1)
    )
    assert client._cloud_configured() is False


async def test_cloud_error_and_settings_repr_never_leak_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "thk_synthetic_super_secret_123456"
    masked = "sk-synthetic****tail"
    settings = _settings(llm_cloud_api_key=secret)
    client = llm_router.LLMClient(settings, budget=_budget(max_requests=2))
    assert secret not in repr(settings)

    _mock_litellm(monkeypatch, fail=RuntimeError(f"rejected {secret} and {masked}"))
    with pytest.raises(llm_router.LLMUnavailable) as excinfo:
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert secret not in str(excinfo.value)
    assert secret not in (client.last_error or "")
    assert masked not in str(excinfo.value)


def _bridge_config() -> BridgeConfig:
    return BridgeConfig(
        token="synthetic-worker-token",
        budget=_budget(),
        visible_models=frozenset({HERMES_MODEL}),
    )


def test_hermes_bridge_route_is_single_token_harbor_model() -> None:
    route = MODELS[HERMES_MODEL]
    assert route.provider == "openai"
    assert route.upstream_model == "qwen3.7-flash"
    assert route.api_key_env == "TOKEN_HARBOR_API_KEY"
    assert route.base_url == "https://tokenharbor.ai/v1"
    assert _visible_model_ids(_bridge_config()) == (HERMES_MODEL,)
    assert bridge_serve.bridge_visible_model_from_env() == HERMES_MODEL


def test_bridge_visible_model_env_is_fixed_to_qwen37_flash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SAHAYAK_BRIDGE_VISIBLE_MODEL", raising=False)
    assert bridge_serve.bridge_visible_model_from_env() == HERMES_MODEL
    monkeypatch.setenv("SAHAYAK_BRIDGE_VISIBLE_MODEL", "sahayak-gpt-4o-mini")
    with pytest.raises(ValueError, match="fixed"):
        bridge_serve.bridge_visible_model_from_env()


def test_bridge_refuses_any_model_except_the_single_visible_one() -> None:
    cfg = _bridge_config()
    seen: list[Any] = []

    def completer(route: Any, messages: Any, max_tokens: int, tools: Any) -> dict[str, Any]:
        seen.append((route, messages, max_tokens, tools))
        return {
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 11, "completion_tokens": 5},
        }

    with pytest.raises(BridgeError) as excinfo:
        handle_chat(
            {"model": "sahayak-gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            cfg,
            completer,
        )
    assert excinfo.value.status == 400
    assert HERMES_MODEL in excinfo.value.message
    assert seen == []

    result = handle_chat(
        {"model": HERMES_MODEL, "messages": [{"role": "user", "content": "hi"}]},
        cfg,
        completer,
    )
    assert result["model"] == HERMES_MODEL
    assert seen[0][0].upstream_model == "qwen3.7-flash"
    assert seen[0][0].base_url == "https://tokenharbor.ai/v1"
    assert cfg.budget.used_requests == 1
    assert cfg.budget.used_input_tokens == 11
    assert cfg.budget.used_output_tokens == 5


def test_bridge_litellm_completer_uses_token_harbor_endpoint_and_scoped_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "thk_synthetic_bridge_upstream_key")
    seen: dict[str, Any] = {}

    class _Choice:
        def __init__(self) -> None:
            self.message = type("_M", (), {"content": "hello", "tool_calls": None})()
            self.finish_reason = "stop"

    class _Usage:
        prompt_tokens = 3
        completion_tokens = 2
        total_tokens = 5

    class _CompletionResp:
        def __init__(self) -> None:
            self.choices = [_Choice()]
            self.usage = _Usage()

    def _completion(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return _CompletionResp()

    monkeypatch.setattr(litellm, "completion", _completion)
    out = make_litellm_completer()(
        MODELS[HERMES_MODEL], [{"role": "user", "content": "hi"}], 64, None
    )
    assert seen["model"] == "openai/qwen3.7-flash"
    assert seen["api_base"] == "https://tokenharbor.ai/v1"
    assert seen["api_key"] == "thk_synthetic_bridge_upstream_key"
    assert seen["num_retries"] == 0
    assert out["message"]["content"] == "hello"


def test_cloud_runtime_env_examples_are_token_harbor_first_and_placeholder_only() -> None:
    app = (ROOT / "deploy" / "cloud" / "runtime" / "sahayak.env.example").read_text(
        encoding="utf-8"
    )
    bridge = (ROOT / "deploy" / "cloud" / "runtime" / "bridge.env.example").read_text(
        encoding="utf-8"
    )
    proxy = (ROOT / "deploy" / "cloud" / "runtime" / "hermes-proxy.env.example").read_text(
        encoding="utf-8"
    )

    assert "LLM_MODE=auto" in app
    assert "LLM_MODEL_CLOUD=openai/qwen3.7-flash" in app
    assert "LLM_CLOUD_BASE_URL=https://tokenharbor.ai/v1" in app
    assert "LLM_CLOUD_API_KEY=replace-with-" in app
    assert "LLM_ALLOW_CLOUD=true" in app
    assert "SAHAYAK_BRIDGE_URL=http://172.30.0.2:8791/v1" in app
    assert "SAHAYAK_BRIDGE_MODEL=sahayak-qwen37-flash" in app
    assert "host.docker.internal" not in app

    assert "SAHAYAK_BRIDGE_HOST=172.30.0.1" in bridge
    assert "SAHAYAK_BRIDGE_VISIBLE_MODEL=sahayak-qwen37-flash" in bridge
    assert "TOKEN_HARBOR_API_KEY=replace-with-" in bridge
    assert (
        "SAHAYAK_BRIDGE_LEDGER=/var/lib/sahayak/data/state/authorization/daily_budget.json"
        in bridge
    )
    assert "WORKER_TOKEN=replace-with-" in proxy and "UPSTREAM_TOKEN=replace-with-" in proxy
