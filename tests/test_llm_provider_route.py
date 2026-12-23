"""Mock-only integration coverage for the explicit registry-backed LLM route."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.agent.executor import chat_with_tools
from core.api_budget import PRICES, RequestBudget
from core.config import Settings
from core.db.models import ChannelIdentity, User
from core.db.settings import set_setting
from core.deps import _OwnerResolver, _ProviderSelector
from core.models.llm_router import LLMClient, LLMUnavailable
from core.models.provider_registry import (
    EndpointResolution,
    PricingMetadata,
    ProbeMessage,
    ProviderConfig,
    ProviderConfigProtocol,
    ProviderProbe,
    ProviderRegistry,
    canonical_config_hash,
)
from core.tools.registry import ToolRegistry

OWNER_ID = uuid.UUID("bedc87db-4bd1-4568-a86b-8fe36842a1fc")
PROVIDER_ID = uuid.UUID("cedc87db-4bd1-4568-a86b-8fe36842a1fc")
CREDENTIAL = "synthetic-credential-never-log"


class MemoryRepository:
    """Transaction-capable registry stub for explicit approval lifecycle tests."""

    def __init__(self) -> None:
        self.records: dict[str, ProviderConfig] = {}
        self._lock = asyncio.Lock()

    async def add(self, provider: ProviderConfig) -> ProviderConfig:
        self.records[provider.id] = provider
        return provider

    async def get(self, provider_id: str) -> ProviderConfig | None:
        return self.records.get(provider_id)

    async def list(self) -> tuple[ProviderConfig, ...]:
        return tuple(self.records.values())

    async def update(self, provider: ProviderConfig, *, expected_version: int) -> ProviderConfig:
        current = self.records.get(provider.id)
        if current is None or current.version != expected_version:
            raise RuntimeError("compare-and-set failed")
        self.records[provider.id] = provider
        return provider

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        async with self._lock:
            before = self.records.copy()
            try:
                yield
            except BaseException:
                self.records = before
                raise

    def activation_transaction(self) -> Any:
        return self.transaction()


class StaticSelector:
    def __init__(self, repository: MemoryRepository, selected_id: str | None = None) -> None:
        self._repository = repository
        self.selected_id = selected_id
        self.requested_ids: list[str] = []
        self.selection_reads = 0

    async def load_active_selection(self) -> str | None:
        self.selection_reads += 1
        return self.selected_id

    async def select_active(self, provider_id: str) -> ProviderConfigProtocol | None:
        self.requested_ids.append(provider_id)
        provider = await self._repository.get(provider_id)
        if provider is None or provider.status != "active" or provider.validated_at is None:
            return None
        return provider


class StaticOwner:
    async def resolve_owner_id(self) -> uuid.UUID:
        return OWNER_ID


class FakeVault:
    def __init__(self, value: str = CREDENTIAL) -> None:
        self.value = value
        self.calls: list[tuple[str, str, str]] = []

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        self.calls.append((secret_id, owner_id, purpose))
        return self.value

    def __repr__(self) -> str:
        return "FakeVault()"


def _budget() -> RequestBudget:
    return RequestBudget(
        max_requests=4,
        max_input_tokens=10_000,
        max_output_tokens=2_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(PRICES),
    )


def _provider(*, status: str = "registered") -> ProviderConfig:
    price = PRICES["gpt-4o-mini"]
    candidate = ProviderConfig(
        id=str(PROVIDER_ID),
        name="Reviewed provider",
        provider_type="llm",
        base_url="https://api.example.com/v1",
        model_id="gpt-4o-mini",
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
        status=status,  # type: ignore[arg-type]
        version=1 if status == "registered" else 4,
        validated_at=datetime(2026, 1, 1, tzinfo=UTC) if status == "active" else None,
    )
    return replace(candidate, config_hash=canonical_config_hash(candidate))


def _registry(repository: MemoryRepository) -> ProviderRegistry:
    price = _provider().pricing

    class Probe:
        async def __call__(
            self, _provider: ProviderConfigProtocol, _messages: tuple[ProbeMessage, ...]
        ) -> bool:
            return True

    return ProviderRegistry(
        repository,
        cast(ProviderProbe, Probe()),
        approved_pricing={("llm", "gpt-4o-mini"): price},
        endpoint_validator=lambda _host: EndpointResolution(True, ("8.8.8.8",)),
    )


def _client(
    settings: Settings,
    *,
    budget: RequestBudget,
    repository: MemoryRepository,
    completer: Any,
    vault: FakeVault | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    selected_id: str | None = None,
) -> LLMClient:
    return LLMClient(
        settings,
        budget=budget,
        transport=transport,
        provider_vault=vault,
        provider_completer=completer,
        provider_selector=StaticSelector(repository, selected_id),
        owner_resolver=StaticOwner(),
    )


async def test_registered_provider_cannot_be_selected_until_approved_active() -> None:
    repository = MemoryRepository()
    registry = _registry(repository)
    registered = await registry.register(_provider())
    assert registered.status == "registered"

    completer_calls = 0

    async def completer(*_args: Any) -> dict[str, Any]:
        nonlocal completer_calls
        completer_calls += 1
        return {"text": "should not run"}

    budget = _budget()
    client = _client(
        Settings(_env_file=None, llm_mode="fake"),
        budget=budget,
        repository=repository,
        completer=completer,
        vault=FakeVault(),
    )
    with pytest.raises(LLMUnavailable, match="active validated"):
        await client.complete(
            "fast",
            [{"role": "user", "content": "hi"}],
            mode_override=f"provider://{registered.id}",
        )
    assert completer_calls == 0
    assert budget.used_requests == 0


async def test_approved_active_provider_is_used_only_on_its_explicit_route() -> None:
    repository = MemoryRepository()
    registry = _registry(repository)
    registered = await registry.register(_provider())
    validated = await registry.validate(registered.id)
    proposal = await registry.propose_activation(validated.id)
    active = await registry.activate(proposal, proposal.config_hash)
    assert active.status == "active"
    assert active.validated_at is not None

    calls: list[tuple[str, int, str | None]] = []

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        max_tokens: int,
        api_key: str | None,
    ) -> dict[str, Any]:
        calls.append((provider.id, max_tokens, api_key))
        return {"text": "approved route", "usage": {"prompt_tokens": 4, "completion_tokens": 3}}

    settings = Settings(_env_file=None, llm_mode="fake", llm_max_output_tokens=20)
    budget = _budget()
    vault = FakeVault()
    client = _client(
        settings,
        budget=budget,
        repository=repository,
        completer=completer,
        vault=vault,
    )

    fallback = await client.complete(
        "fast", [{"role": "user", "content": "hi"}], mode_override="fake"
    )
    assert fallback.model == "fake"
    assert calls == []

    result = await client.complete(
        "fast",
        [{"role": "user", "content": "hi"}],
        max_tokens=50,
        mode_override=f"provider://{active.id}",
    )

    assert result.text == "approved route"
    assert result.model == active.model_id
    assert result.input_tokens == 4
    assert result.output_tokens == 3
    assert calls == [(active.id, 20, CREDENTIAL)]
    assert vault.calls == [("integration/provider-key", str(OWNER_ID), "llm_provider")]
    assert cast(StaticSelector, client._provider_selector).selection_reads == 0
    assert client._budget is budget
    assert budget.used_requests == 1
    assert budget.used_input_tokens == 4
    assert budget.used_output_tokens == 3


async def test_provider_failure_never_switches_and_hides_secret(
    settings: Settings,
) -> None:
    repository = MemoryRepository()
    active = _provider(status="active")
    repository.records[active.id] = active
    calls: list[str] = []
    local_attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        local_attempts.append(request.url.path)
        return httpx.Response(200, json={"models": []})

    async def fail(
        _provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        api_key: str | None,
    ) -> dict[str, Any]:
        assert api_key == CREDENTIAL
        calls.append("explicit")
        raise RuntimeError(CREDENTIAL)

    from structlog.testing import capture_logs

    client = _client(
        settings.model_copy(update={"llm_mode": "local"}),
        budget=_budget(),
        repository=repository,
        completer=fail,
        vault=FakeVault(),
        transport=httpx.MockTransport(handler),
    )
    with capture_logs() as logs:
        with pytest.raises(LLMUnavailable, match="provider completion failed") as error:
            await client.complete(
                "smart",
                [{"role": "user", "content": "hi"}],
                mode_override=f"provider://{active.id}",
            )

    assert CREDENTIAL not in str(error.value)
    assert CREDENTIAL not in repr(client)
    assert CREDENTIAL not in repr(client._provider_vault)
    assert all(CREDENTIAL not in repr(record) for record in logs)
    assert calls == ["explicit"]
    assert local_attempts == []


async def test_existing_environment_route_remains_default_and_unchanged() -> None:
    repository = MemoryRepository()
    repository.records[PROVIDER_ID.__str__()] = _provider(status="active")
    provider_calls: list[str] = []
    requests: list[str] = []

    async def completer(*_args: Any) -> dict[str, Any]:
        provider_calls.append("registry")
        return {"text": "wrong route"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "gemma3:4b"}]})
        return httpx.Response(
            200,
            json={
                "model": "gemma3:4b",
                "message": {"role": "assistant", "content": "environment route"},
                "prompt_eval_count": 5,
                "eval_count": 2,
            },
        )

    settings = Settings(
        _env_file=None,
        llm_mode="local",
        ollama_base_url="http://localhost:11434",
    )
    client = _client(
        settings,
        budget=_budget(),
        repository=repository,
        completer=completer,
        vault=FakeVault(),
        transport=httpx.MockTransport(handler),
    )

    result = await client.complete("fast", [{"role": "user", "content": "hi"}])

    assert result.text == "environment route"
    assert result.input_tokens == 5
    assert result.output_tokens == 2
    assert requests == ["GET /api/tags", "POST /api/chat"]
    assert provider_calls == []


def _active_provider(
    *,
    provider_id: uuid.UUID,
    model_id: str,
    name: str,
    output: str,
) -> ProviderConfig:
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


async def test_explicit_provider_ids_route_to_distinct_fake_outputs() -> None:
    repository = MemoryRepository()
    provider_a = _active_provider(
        provider_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        model_id="gpt-4o-mini",
        name="Provider A",
        output="provider A",
    )
    provider_b = _active_provider(
        provider_id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        model_id="gemini-3.5-flash-lite",
        name="Provider B",
        output="provider B",
    )
    repository.records[provider_a.id] = provider_a
    repository.records[provider_b.id] = provider_b
    invoked: list[str] = []

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        invoked.append(provider.id)
        return {"text": provider.name}

    client = _client(
        Settings(_env_file=None, llm_mode="fake"),
        budget=_budget(),
        repository=repository,
        completer=completer,
        vault=FakeVault(),
    )
    messages = [{"role": "user", "content": "hi"}]

    result_a = await client.complete("fast", messages, mode_override=f"provider://{provider_a.id}")
    result_b = await client.complete("fast", messages, mode_override=f"provider://{provider_b.id}")

    assert (result_a.text, result_a.model) == ("Provider A", "gpt-4o-mini")
    assert (result_b.text, result_b.model) == ("Provider B", "gemini-3.5-flash-lite")
    assert invoked == [provider_a.id, provider_b.id]


async def test_persisted_owner_selection_drives_llm_client_route(
    _shared_db: async_sessionmaker[AsyncSession],
) -> None:
    owner_id = OWNER_ID
    async with _shared_db() as session:
        session.add(User(id=owner_id, display_name="Owner", role="owner"))
        session.add(
            ChannelIdentity(
                user_id=owner_id,
                channel="telegram",
                channel_user_id="provider-route-owner",
                allowed=True,
            )
        )
        await set_setting(
            session,
            f"owner:{owner_id}:llm.active_provider",
            "22222222-2222-4222-8222-222222222222",
        )
        await session.commit()

    owner_resolver = _OwnerResolver(_shared_db, "provider-route-owner")
    persisted_selector = _ProviderSelector(_shared_db, owner_resolver)
    assert await persisted_selector.load_active_selection() == (
        "22222222-2222-4222-8222-222222222222"
    )

    repository = MemoryRepository()
    provider_a = _active_provider(
        provider_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        model_id="gpt-4o-mini",
        name="Provider A",
        output="provider A",
    )
    provider_b = _active_provider(
        provider_id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        model_id="gemini-3.5-flash-lite",
        name="Provider B",
        output="provider B",
    )
    repository.records.update({provider_a.id: provider_a, provider_b.id: provider_b})
    active_routes = StaticSelector(repository)

    class PersistedRouteSelector:
        async def load_active_selection(self) -> str | None:
            return await persisted_selector.load_active_selection()

        async def select_active(self, provider_id: str) -> ProviderConfigProtocol | None:
            return await active_routes.select_active(provider_id)

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        return {"text": provider.name}

    client = LLMClient(
        Settings(_env_file=None, llm_mode="fake"),
        budget=_budget(),
        provider_vault=FakeVault(),
        provider_completer=completer,
        provider_selector=PersistedRouteSelector(),
        owner_resolver=StaticOwner(),
    )
    result = await client.complete("fast", [{"role": "user", "content": "hi"}])

    assert result.text == "Provider B"
    assert result.model == "gemini-3.5-flash-lite"
    assert active_routes.requested_ids == [provider_b.id]


async def test_persisted_active_provider_is_used_without_explicit_route() -> None:
    repository = MemoryRepository()
    provider_a = _active_provider(
        provider_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        model_id="gpt-4o-mini",
        name="Provider A",
        output="provider A",
    )
    provider_b = _active_provider(
        provider_id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        model_id="gemini-3.5-flash-lite",
        name="Provider B",
        output="provider B",
    )
    repository.records[provider_a.id] = provider_a
    repository.records[provider_b.id] = provider_b

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        return {"text": provider.model_id, "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    budget = _budget()
    client = _client(
        Settings(_env_file=None, llm_mode="fake"),
        budget=budget,
        repository=repository,
        completer=completer,
        vault=FakeVault(),
        selected_id=provider_b.id,
    )

    result = await client.complete(
        "fast", [{"role": "user", "content": "hi"}], mode_override="auto"
    )

    assert result.text == "gemini-3.5-flash-lite"
    assert result.model == "gemini-3.5-flash-lite"
    assert budget.used_requests == 1
    assert budget.used_input_tokens == 1
    assert budget.used_output_tokens == 1


async def test_conversation_tool_loop_passes_the_users_explicit_selection() -> None:
    repository = MemoryRepository()
    provider_b = _active_provider(
        provider_id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        model_id="gemini-3.5-flash-lite",
        name="Provider B",
        output="provider B",
    )
    repository.records[provider_b.id] = provider_b

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        return {"text": provider.name}

    client = _client(
        Settings(_env_file=None, llm_mode="fake"),
        budget=_budget(),
        repository=repository,
        completer=completer,
        vault=FakeVault(),
    )
    result = await chat_with_tools(
        client,
        ToolRegistry([]),
        [{"role": "user", "content": "hi"}],
        mode_override=f"provider://{provider_b.id}",
    )

    assert result.text == "Provider B"
    assert result.model == "gemini-3.5-flash-lite"


async def test_persisted_active_provider_failure_does_not_fall_back_to_other_provider() -> None:
    repository = MemoryRepository()
    provider_a = _active_provider(
        provider_id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        model_id="gpt-4o-mini",
        name="Provider A",
        output="provider A",
    )
    provider_b = _active_provider(
        provider_id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        model_id="gemini-3.5-flash-lite",
        name="Provider B",
        output="provider B",
    )
    repository.records[provider_a.id] = provider_a
    repository.records[provider_b.id] = provider_b

    async def completer(
        provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        if provider.id == provider_b.id:
            raise RuntimeError("provider B failed")
        return {"text": provider.model_id, "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    client = _client(
        Settings(_env_file=None, llm_mode="fake"),
        budget=_budget(),
        repository=repository,
        completer=completer,
        vault=FakeVault(),
        selected_id=provider_b.id,
    )

    with pytest.raises(LLMUnavailable, match="provider completion failed"):
        await client.complete("fast", [{"role": "user", "content": "hi"}])
