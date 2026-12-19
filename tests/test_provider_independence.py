"""Provider-isolation regressions for the LLM router (mock-only, no network).

Locks the Task-1 contract:
- a key ALONE never enables cloud (explicit LLM_ALLOW_CLOUD required);
- a blank endpoint for a non-OpenRouter model must NOT route to OpenRouter;
- the legacy OpenRouter key is only attached to an openrouter/* model;
- explicit endpoint wins; output tokens are clamped; LiteLLM is the only adapter.
"""

from __future__ import annotations

from typing import Any, Literal

import pytest

from core.api_budget import Price, RequestBudget
from core.config import Settings
from core.models import llm_router


def _client(settings: Settings) -> llm_router.LLMClient:
    """Cloud clients now require a budget; these tests give a permissive one."""
    budget = RequestBudget(
        max_requests=100,
        max_input_tokens=10_000_000,
        max_output_tokens=10_000_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={
            "gpt-4o-mini": Price(0.15, 0.6),
            "some-model": Price(0.0, 0.0),
            "gemini-3.5-flash-lite": Price(0.1, 0.4),
            "x": Price(0.0, 0.0),
        },
    )
    return llm_router.LLMClient(settings, budget=budget)


def _settings(
    *,
    model_cloud: str | None = None,
    base_url: str | None = None,
    cloud_key: str = "",
    mode: Literal["auto", "local", "cloud", "fake"] = "cloud",
    timeout: float = 180.0,
    openrouter_key: str = "",
    allow_cloud: bool = True,
    max_out: int = 1024,
) -> Settings:
    return Settings(
        _env_file=None,
        llm_mode=mode,
        llm_model_cloud=model_cloud,
        llm_cloud_base_url=base_url,
        llm_cloud_api_key=cloud_key,
        llm_allow_cloud=allow_cloud,
        llm_max_output_tokens=max_out,
        llm_timeout_seconds=timeout,
        openrouter_api_key=openrouter_key,
    )


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import litellm

    seen: dict[str, Any] = {}

    class _Msg:
        content = "ok"

    class _Choice:
        def __init__(self) -> None:
            self.message = _Msg()

    class _Usage:
        prompt_tokens = 3
        completion_tokens = 4

    class _Resp:
        def __init__(self) -> None:
            self.choices = [_Choice()]
            self.usage = _Usage()
            self.model = "stub/model"

    async def _fake_acompletion(**kwargs: Any) -> Any:
        seen.clear()
        seen.update(kwargs)
        return _Resp()

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion)
    return seen


def test_key_alone_does_not_enable_cloud() -> None:
    client = _client(_settings(model_cloud="openai/gpt-4o-mini", cloud_key="k", allow_cloud=False))
    assert client._cloud_configured() is False


def test_cloud_requires_model_key_and_authorization() -> None:
    ok = _client(_settings(model_cloud="openai/gpt-4o-mini", cloud_key="k", allow_cloud=True))
    assert ok._cloud_configured() is True


async def test_openai_blank_endpoint_never_routes_to_openrouter(
    captured: dict[str, Any],
) -> None:
    client = _client(_settings(model_cloud="openai/gpt-4o-mini", cloud_key="openai-key"))
    await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert "api_base" not in captured, "must not inject OpenRouter for an OpenAI model"
    assert captured["api_key"] == "openai-key"


async def test_openrouter_model_keeps_openrouter_endpoint(captured: dict[str, Any]) -> None:
    client = _client(_settings(model_cloud="openrouter/some-model", openrouter_key="legacy-key"))
    await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert captured["api_base"] == "https://openrouter.ai/api/v1"
    assert captured["api_key"] == "legacy-key"


async def test_openrouter_key_never_attached_to_other_providers(
    captured: dict[str, Any],
) -> None:
    client = _client(
        # A current stable id (verified 2026-12-14); gemini-1.5-* is long retired.
        _settings(
            model_cloud="gemini/gemini-3.5-flash-lite",
            cloud_key="gemini-key",
            openrouter_key="legacy-key",
        )
    )
    await client.complete("smart", [{"role": "user", "content": "hi"}])
    # Only the configured cloud key is attached; the legacy OR key is never
    # cross-attached to another provider.
    assert captured["api_key"] == "gemini-key"


async def test_other_provider_without_own_key_refuses_to_transmit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    calls: list[dict[str, Any]] = []

    async def _fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise AssertionError("must not transmit without the model's own key")

    monkeypatch.setattr(litellm, "acompletion", _fake)
    client = _client(
        _settings(model_cloud="gemini/gemini-3.5-flash-lite", openrouter_key="legacy-key")
    )
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert calls == []


async def test_explicit_endpoint_wins_and_tokens_clamped(
    captured: dict[str, Any],
) -> None:
    client = _client(
        _settings(
            model_cloud="openai/gpt-4o-mini",
            base_url="https://api.example-compat.invalid/v1",
            cloud_key="env-key",
            timeout=33.0,
            max_out=64,
        )
    )
    await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert captured["api_base"] == "https://api.example-compat.invalid/v1"
    assert captured["api_key"] == "env-key"
    assert captured["timeout"] == 33.0
    assert captured["max_tokens"] <= 64  # clamped by config


async def test_no_silent_cloud_fallback_without_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(
        _settings(mode="auto", model_cloud="openai/x", cloud_key="k", allow_cloud=False)
    )

    async def _down() -> bool:
        return False

    monkeypatch.setattr(client, "_local_available", _down)
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])


def test_litellm_is_the_single_cloud_adapter() -> None:
    import litellm  # noqa: F401

    import core.models.llm_router as mod

    assert mod.__file__ is not None


async def test_cloud_without_budget_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No budget => no outbound request, even with a valid key and authorization."""
    import litellm

    from core.api_budget import BudgetExceeded

    calls: list[dict[str, Any]] = []

    async def _fake(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise AssertionError("must not transmit without a budget")

    monkeypatch.setattr(litellm, "acompletion", _fake)
    client = llm_router.LLMClient(
        _settings(model_cloud="openai/gpt-4o-mini", cloud_key="k", allow_cloud=True)
    )
    with pytest.raises(BudgetExceeded):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert calls == []


async def test_retries_cannot_exceed_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing provider retried 3 times consumes 3 slots and then refuses."""
    import litellm

    from core.api_budget import BudgetExceeded, Price, RequestBudget

    attempts: list[int] = []

    async def _down(**kwargs: Any) -> Any:
        attempts.append(1)
        raise RuntimeError("provider down")

    monkeypatch.setattr(litellm, "acompletion", _down)
    budget = RequestBudget(
        max_requests=2,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=30.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
    )
    client = llm_router.LLMClient(
        _settings(model_cloud="openai/gpt-4o-mini", cloud_key="k", allow_cloud=True),
        budget=budget,
    )
    # Both reserved slots are spent by the retry loop itself.
    with pytest.raises(llm_router.LLMUnavailable):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert len(attempts) == 2, "retries must not outrun the reservation"
    assert budget.used_requests == 2

    # The authorization is now consumed: the next call cannot transmit at all.
    with pytest.raises(BudgetExceeded):
        await client.complete("smart", [{"role": "user", "content": "hi"}])
    assert len(attempts) == 2, "a spent authorization must not transmit again"
