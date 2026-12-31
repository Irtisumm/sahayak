"""Focused security and lifecycle tests for the injected provider registry."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from core.models.provider_registry import (
    DuplicateProviderName,
    EndpointResolution,
    EndpointValidator,
    PricingMetadata,
    ProbeMessage,
    ProviderConfig,
    ProviderConfigProtocol,
    ProviderRegistry,
    ProviderValidationError,
    StaleApproval,
    canonical_config_hash,
)


class MemoryRepository:
    """Small transaction-capable in-memory repository for isolated tests."""

    def __init__(self) -> None:
        self.records: dict[str, ProviderConfig] = {}
        self._lock = asyncio.Lock()

    async def add(self, provider: ProviderConfig) -> ProviderConfig:
        if any(row.name.casefold() == provider.name.casefold() for row in self.records.values()):
            raise RuntimeError("duplicate provider name")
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
            snapshot = self.records.copy()
            try:
                yield
            except BaseException:
                self.records = snapshot
                raise

    def activation_transaction(self) -> AbstractAsyncContextManager[None]:
        return self.transaction()


class Probe:
    def __init__(self) -> None:
        self.result = True
        self.calls: list[tuple[str, tuple[ProbeMessage, ...]]] = []
        self.activation_gate: asyncio.Event | None = None
        self.activation_waiters = 0
        self.activation_arrivals = 0
        self.provider_states: list[str] = []
        self.block_probe = False

    async def __call__(
        self, provider: ProviderConfigProtocol, messages: tuple[ProbeMessage, ...]
    ) -> bool:
        self.calls.append((provider.id, messages))
        self.provider_states.append(provider.status)
        if self.block_probe:
            await asyncio.Event().wait()
        if self.activation_gate is not None:
            self.activation_arrivals += 1
            if self.activation_arrivals >= self.activation_waiters:
                self.activation_gate.set()
            await asyncio.wait_for(self.activation_gate.wait(), timeout=5.0)
        return self.result


def _pricing() -> PricingMetadata:
    return PricingMetadata(
        input_per_million_usd=0.2,
        output_per_million_usd=0.6,
        reviewed_by="owner",
        reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _provider(
    provider_id: str | None = None,
    *,
    name: str = "Primary",
    base_url: str = "https://api.openai.com/v1",
    model_id: str = "sample/model-1",
    provider_type: str = "custom",
    secret_id: str | None = "vault://tests/provider-key",
) -> ProviderConfig:
    return ProviderConfig(
        id=provider_id or str(uuid.uuid4()),
        name=name,
        provider_type=provider_type,
        base_url=base_url,
        model_id=model_id,
        auth_method="secret_ref" if secret_id else "none",
        secret_id=secret_id,
        capabilities=("chat",),
        context_window=8192,
        max_output_tokens=1024,
        timeout_seconds=3.0,
        concurrency_limit=4,
        pricing=_pricing(),
    )


def _registry(
    repository: MemoryRepository | None = None,
    probe: Probe | None = None,
    *,
    allow_loopback_http: bool = False,
    endpoint_validator: EndpointValidator | None = lambda _host: EndpointResolution(
        dnssec_validated=True, addresses=("8.8.8.8",)
    ),
) -> tuple[ProviderRegistry, MemoryRepository, Probe]:
    repo = repository or MemoryRepository()
    callback = probe or Probe()
    registry = ProviderRegistry(
        repo,
        callback,
        approved_pricing={("custom", "sample/model-1"): _pricing()},
        endpoint_validator=endpoint_validator,
        allow_loopback_http=allow_loopback_http,
    )
    return registry, repo, callback


async def _register_validated(
    registry: ProviderRegistry, provider: ProviderConfig | None = None
) -> ProviderConfig:
    added = await registry.register(provider or _provider())
    assert added.status == "registered"
    assert added.config_hash
    validated = await registry.validate(added.id)
    assert validated.status == "validated"
    assert validated.validated_at is not None
    return validated


async def test_lifecycle_requires_approval_before_activation() -> None:
    registry, repository, probe = _registry()
    validated = await _register_validated(registry)
    stored = await repository.get(validated.id)
    assert stored is not None and stored.status == "validated"

    proposal = await registry.propose_activation(validated.id)
    with pytest.raises(StaleApproval):
        await registry.activate(proposal, "0" * 64)
    stored = await repository.get(validated.id)
    assert stored is not None and stored.status == "validated"
    assert len(probe.calls) == 1

    active = await registry.activate(proposal, proposal.config_hash)
    assert active.status == "active"
    assert len(probe.calls) == 2


async def test_failed_activation_probe_preserves_known_good_active_provider() -> None:
    registry, repository, probe = _registry()
    first = await _register_validated(registry, _provider(name="First"))
    first_proposal = await registry.propose_activation(first.id)
    assert (await registry.activate(first_proposal, first_proposal.config_hash)).status == "active"

    second = await _register_validated(registry, _provider(name="Second"))
    proposal = await registry.propose_activation(second.id)
    probe.result = False
    failed = await registry.activate(proposal, proposal.config_hash)

    assert failed.status == "unhealthy"
    active = await repository.get(first.id)
    rejected = await repository.get(second.id)
    assert active is not None and active.status == "active"
    assert rejected is not None and rejected.status == "unhealthy"
    assert sum(record.status == "active" for record in await repository.list()) == 1


async def test_activation_serializes_concurrent_requests_to_single_active_provider() -> None:
    repository = MemoryRepository()
    probe = Probe()
    first_registry, _, _ = _registry(repository, probe)
    second_registry = ProviderRegistry(
        repository,
        probe,
        approved_pricing={("custom", "sample/model-1"): _pricing()},
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("8.8.4.4",)
        ),
    )
    first = await _register_validated(first_registry, _provider(name="First"))
    second = await _register_validated(second_registry, _provider(name="Second"))
    first_proposal = await first_registry.propose_activation(first.id)
    second_proposal = await second_registry.propose_activation(second.id)

    probe.activation_gate = asyncio.Event()
    probe.activation_waiters = 2
    results = await asyncio.gather(
        first_registry.activate(first_proposal, first_proposal.config_hash),
        second_registry.activate(second_proposal, second_proposal.config_hash),
        return_exceptions=True,
    )

    records = await repository.list()
    assert sum(record.status == "active" for record in records) == 1
    assert all(not isinstance(result, BaseException) for result in results)


async def test_activation_fails_closed_without_repository_lock_adapter() -> None:
    repository = MemoryRepository()
    registry, _, _ = _registry(repository)
    validated = await _register_validated(registry)
    proposal = await registry.propose_activation(validated.id)
    repository.activation_transaction = None  # type: ignore[assignment]

    with pytest.raises(Exception, match="provider-wide activation serialization is not configured"):
        await registry.activate(proposal, proposal.config_hash)
    stored = await repository.get(validated.id)
    assert stored is not None and stored.status == "validated"


async def test_activation_requires_the_exact_approved_hash_and_version() -> None:
    registry, repository, probe = _registry()
    validated = await _register_validated(registry)
    proposal = await registry.propose_activation(validated.id)

    with pytest.raises(StaleApproval):
        await registry.activate(proposal, proposal.config_hash.upper())
    assert len(probe.calls) == 1
    stored = await repository.get(validated.id)
    assert stored is not None
    assert stored.status == "validated"
    assert stored.version == proposal.version

    stale_version = replace(proposal, version=proposal.version + 1)
    with pytest.raises(StaleApproval):
        await registry.activate(stale_version, proposal.config_hash)
    assert len(probe.calls) == 1


async def test_activation_rolls_back_previous_provider_if_target_cas_fails() -> None:
    registry, repository, _ = _registry()
    first = await _register_validated(registry, _provider(name="First"))
    proposal = await registry.propose_activation(first.id)
    assert (await registry.activate(proposal, proposal.config_hash)).status == "active"

    second = await _register_validated(registry, _provider(name="Second"))
    second_proposal = await registry.propose_activation(second.id)
    original_update = repository.update

    async def fail_target_update(
        provider: ProviderConfig, *, expected_version: int
    ) -> ProviderConfig:
        if provider.id == second.id and provider.status == "active":
            raise RuntimeError("synthetic target CAS failure")
        return await original_update(provider, expected_version=expected_version)

    repository.update = fail_target_update  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="synthetic target CAS failure"):
        await registry.activate(second_proposal, second_proposal.config_hash)

    first_stored = await repository.get(first.id)
    second_stored = await repository.get(second.id)
    assert first_stored is not None and first_stored.status == "active"
    assert second_stored is not None and second_stored.status == "validated"
    assert sum(record.status == "active" for record in await repository.list()) == 1


async def test_stale_version_and_stale_config_hash_are_rejected() -> None:
    registry, repository, _ = _registry()
    validated = await _register_validated(registry)
    proposal = await registry.propose_activation(validated.id)
    current = await repository.get(validated.id)
    assert current is not None
    await repository.update(
        replace(current, version=current.version + 1), expected_version=current.version
    )

    with pytest.raises(StaleApproval):
        await registry.activate(proposal, proposal.config_hash)


async def test_duplicate_names_are_case_insensitive() -> None:
    registry, _, _ = _registry()
    await registry.register(_provider(name="Service"))
    with pytest.raises(DuplicateProviderName):
        await registry.register(_provider(name="service"))


async def test_token_pricing_requires_central_approved_catalog_entry() -> None:
    provider = _provider()
    registry = ProviderRegistry(
        MemoryRepository(),
        Probe(),
        approved_pricing={},
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("8.8.8.8",)
        ),
    )

    with pytest.raises(ProviderValidationError, match="reviewed approved metadata"):
        await registry.register(provider)


async def test_provider_price_must_match_central_approved_entry() -> None:
    provider = _provider()
    registry = ProviderRegistry(
        MemoryRepository(),
        Probe(),
        approved_pricing={
            ("custom", "sample/model-1"): PricingMetadata(
                input_per_million_usd=0.2,
                output_per_million_usd=0.6,
                reviewed_by="owner",
                reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        },
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("8.8.8.8",)
        ),
    )

    with pytest.raises(ProviderValidationError, match="central catalog"):
        await registry.register(
            replace(provider, pricing=replace(provider.pricing, output_per_million_usd=0.01))
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1",
        "https://api.example.com.evil.invalid/v1",
        "https://127.0.0.1/v1",
        "https://10.0.0.2/v1",
        "https://169.254.1.1/v1",
        "https://user:pass@api.openai.com/v1",
        "https://api.openai.com/v1?next=http://127.0.0.1",
    ],
)
async def test_malicious_or_unsafe_endpoint_is_rejected(url: str) -> None:
    registry, _, _ = _registry()
    with pytest.raises(ProviderValidationError):
        await registry.register(_provider(base_url=url))


async def test_dns_hosts_fail_closed_without_injected_validator() -> None:
    registry, _, _ = _registry(endpoint_validator=None)
    with pytest.raises(ProviderValidationError, match="resolver"):
        await registry.register(_provider())


async def test_injected_dns_validator_cannot_approve_private_resolution() -> None:
    registry, _, _ = _registry(
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("10.0.0.4",)
        )
    )
    with pytest.raises(ProviderValidationError, match="public"):
        await registry.register(_provider())


async def test_dns_resolution_requires_dnssec_and_public_addresses() -> None:
    insecure, _, _ = _registry(
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=False, addresses=("8.8.8.8",)
        )
    )
    with pytest.raises(ProviderValidationError, match="DNSSEC"):
        await insecure.register(_provider())

    non_public, _, _ = _registry(
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("10.0.0.5",)
        )
    )
    with pytest.raises(ProviderValidationError, match="non-public"):
        await non_public.register(_provider())


async def test_loopback_http_requires_explicit_test_approval() -> None:
    rejected, _, _ = _registry(allow_loopback_http=False)
    with pytest.raises(ProviderValidationError):
        await rejected.register(_provider(base_url="http://127.0.0.1:8080/v1"))

    allowed, _, _ = _registry(allow_loopback_http=True)
    provider = _provider(base_url="http://127.0.0.1:8080/v1")
    assert (await allowed.register(provider)).status == "registered"


@pytest.mark.parametrize("raw_secret", ["sk-live-example", "password", "Bearer abc"])
async def test_raw_secret_is_never_accepted_as_secret_reference(raw_secret: str) -> None:
    registry, _, _ = _registry()
    with pytest.raises(ProviderValidationError, match="secret"):
        await registry.register(_provider(secret_id=raw_secret))


async def test_secret_reference_is_stored_only_as_reference() -> None:
    registry, repository, _ = _registry()
    stored = await registry.register(_provider(secret_id="vault://team/provider-key"))
    assert stored.secret_id == "vault://team/provider-key"
    assert "Bearer " not in repr(stored)
    persisted = await repository.get(stored.id)
    assert persisted is not None and persisted.secret_id == stored.secret_id


async def test_fractional_timeout_preserves_hash_after_repository_roundtrip() -> None:
    registry, repository, _ = _registry()
    original = replace(_provider(), timeout_seconds=3.75)
    stored = await registry.register(original)
    roundtrip = await repository.get(stored.id)
    assert roundtrip is not None
    assert roundtrip.timeout_seconds == 3.75
    assert canonical_config_hash(roundtrip) == stored.config_hash


async def test_custom_provider_requires_openai_compatible_v1_endpoint() -> None:
    registry, _, _ = _registry()
    with pytest.raises(ProviderValidationError, match="/v1"):
        await registry.register(_provider(base_url="https://api.openai.com/other"))
    assert (await registry.register(_provider(name="Accepted"))).status == "registered"


async def test_disable_revoke_and_deterministic_listing() -> None:
    registry, _, _ = _registry()
    await registry.register(replace(_provider(name="Beta"), fallback_priority=2))
    await registry.register(replace(_provider(name="Alpha"), fallback_priority=1))
    assert [provider.name for provider in await registry.list_providers()] == ["Alpha", "Beta"]
    assert (await registry.disable((await registry.list_providers())[0].id)).status == "disabled"
    assert (await registry.revoke((await registry.list_providers())[1].id)).status == "revoked"


async def test_validation_probe_receives_only_fixed_synthetic_content() -> None:
    registry, _, probe = _registry()
    await registry.register(_provider())
    assert (await registry.validate((await registry.list_providers())[0].id)).status == "validated"
    _, messages = probe.calls[0]
    assert len(messages) == 1
    assert messages[0].role == "user"
    assert "provider-check-ok" in messages[0].content


async def test_validation_probe_uses_pending_state_and_fractional_timeout() -> None:
    registry, _repository, probe = _registry()
    provider = replace(_provider(), timeout_seconds=0.25)
    registered = await registry.register(provider)
    assert registered.timeout_seconds == 0.25
    assert registered.status == "registered"

    validated = await registry.validate(registered.id)
    assert validated.status == "validated"
    assert validated.timeout_seconds == 0.25
    assert probe.provider_states == ["pending_validation"]
    assert probe.calls[0][0] == registered.id


async def test_validation_probe_timeout_marks_provider_unhealthy() -> None:
    registry, repository, probe = _registry()
    provider = replace(_provider(), timeout_seconds=0.1)
    registered = await registry.register(provider)
    probe.block_probe = True

    unhealthy = await registry.validate(registered.id)
    assert unhealthy.status == "unhealthy"
    assert unhealthy.validated_at is None
    assert probe.provider_states == ["pending_validation"]
    assert (await repository.get(registered.id)).status == "unhealthy"  # type: ignore[union-attr]


async def test_activation_probe_timeout_keeps_previous_active_provider() -> None:
    registry, repository, probe = _registry()
    first = await _register_validated(registry, _provider(name="First"))
    first_proposal = await registry.propose_activation(first.id)
    assert (await registry.activate(first_proposal, first_proposal.config_hash)).status == "active"

    second = await _register_validated(registry, _provider(name="Second"))
    second_proposal = await registry.propose_activation(second.id)
    probe.block_probe = True
    failed = await registry.activate(second_proposal, second_proposal.config_hash)

    assert failed.status == "unhealthy"
    assert probe.provider_states[-1] == "validated"
    assert (await repository.get(first.id)).status == "active"  # type: ignore[union-attr]
    assert (await repository.get(second.id)).status == "unhealthy"  # type: ignore[union-attr]
