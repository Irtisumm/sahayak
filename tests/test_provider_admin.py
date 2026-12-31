"""Owner-only provider administration behavior on isolated SQLite."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from apps.provider_admin import (
    ProviderAdmin,
    ProviderAdminError,
    ProviderMetadata,
)
from core.db.models import Setting
from core.models.provider_registry import (
    EndpointResolution,
    PricingMetadata,
    ProbeMessage,
    ProviderConfigProtocol,
)
from core.models.provider_runtime import ProviderRuntime
from core.security.crypto import SecretVault

OWNER = "12345"
MASTER_KEY = bytes(32)
SECRET_ID = "test-provider-key"
SECRET_TEXT = "fixture-only-provider-credential"
MODEL = "gpt-4o-mini"
PRICING = PricingMetadata(
    input_per_million_usd=0.15,
    output_per_million_usd=0.60,
    reviewed_by="test-catalog",
    reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
)


class SyntheticProbe:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, tuple[ProbeMessage, ...]]] = []

    async def __call__(
        self, provider: ProviderConfigProtocol, messages: tuple[ProbeMessage, ...]
    ) -> bool:
        self.calls.append((provider.id, messages))
        return self.result


async def _owner_id(deps: Any) -> uuid.UUID:
    async with deps.session_factory() as session:
        owner = await deps.auth.ensure_owner(session, telegram_id=OWNER)
        await session.commit()
        return owner.id


async def _store_secret(deps: Any) -> None:
    owner_id = await _owner_id(deps)
    async with deps.session_factory() as session:
        await SecretVault(session, MASTER_KEY).store(
            SECRET_ID,
            owner_id,
            "provider admin fixture credential",
            SECRET_TEXT,
            "llm_provider",
        )
        await session.commit()


def _admin(deps: Any, probe: SyntheticProbe | None = None) -> tuple[ProviderAdmin, SyntheticProbe]:
    callback = probe or SyntheticProbe()

    async def complete(
        _provider: ProviderConfigProtocol,
        _messages: list[dict[str, Any]],
        _max_tokens: int,
        _api_key: str | None,
    ) -> dict[str, Any]:
        return {"text": "synthetic completion"}

    runtime = ProviderRuntime(vault=SecretVaultResolver(deps), completer=complete)
    service = ProviderAdmin(
        deps,
        probe=callback,
        approved_pricing={("llm", MODEL): PRICING},
        runtime=runtime,
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True, addresses=("8.8.8.8",)
        ),
    )
    return service, callback


class SecretVaultResolver:
    """Runtime resolver opens a fresh SQLite session for each resolve."""

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        async with self._deps.session_factory() as session:
            return await SecretVault(session, MASTER_KEY).resolve(secret_id, owner_id, purpose)


def _metadata(name: str = "Test LLM") -> ProviderMetadata:
    return ProviderMetadata(
        name=name,
        provider_type="llm",
        base_url="https://provider.example.com/v1",
        model_id=MODEL,
        capabilities=("chat",),
        context_window=4096,
        max_output_tokens=512,
        timeout_seconds=3.0,
        concurrency_limit=2,
        pricing=PRICING,
    )


async def _register_validate(service: ProviderAdmin, name: str = "Test LLM") -> str:
    candidate = await service.register_candidate(
        OWNER, _metadata(name), secret_ref=f"vault://{SECRET_ID}"
    )
    assert candidate.status == "registered"
    checked = await service.validate_candidate(OWNER, candidate.id)
    assert checked.status == "validated"
    return candidate.id


async def test_candidate_registration_is_inactive_secret_ref_only_and_owner_only(
    fake_deps: Any,
) -> None:
    await _store_secret(fake_deps)
    service, _ = _admin(fake_deps)

    candidate = await service.register_candidate(
        OWNER, _metadata(), secret_ref=f"vault://{SECRET_ID}"
    )

    assert candidate.status == "registered"
    assert candidate.secret_ref_scheme == "vault"
    assert SECRET_ID not in repr(candidate)
    assert SECRET_TEXT not in repr(candidate)
    assert await service.current_provider(OWNER) is None
    with pytest.raises(PermissionError):
        await service.list_metadata("not-owner")
    with pytest.raises(ProviderAdminError, match="vault reference"):
        await service.register_candidate(OWNER, _metadata("Raw credential"), secret_ref=SECRET_TEXT)
    with pytest.raises(ProviderAdminError, match="unavailable"):
        await service.register_candidate(
            OWNER, _metadata("Foreign reference"), secret_ref="vault://missing-ref"
        )


async def test_validation_is_synthetic_and_failed_validation_stays_inactive(
    fake_deps: Any,
) -> None:
    await _store_secret(fake_deps)
    probe = SyntheticProbe(result=False)
    service, _ = _admin(fake_deps, probe)
    candidate = await service.register_candidate(
        OWNER, _metadata(), secret_ref=f"vault://{SECRET_ID}"
    )

    result = await service.validate_candidate(OWNER, candidate.id)

    assert result.status == "unhealthy"
    assert len(probe.calls) == 1
    assert probe.calls[0][1] == (
        ProbeMessage(role="user", content="Reply with exactly: provider-check-ok."),
    )
    assert await service.current_provider(OWNER) is None


async def test_activation_requires_persisted_owner_approval_then_explicit_selection(
    fake_deps: Any,
) -> None:
    await _store_secret(fake_deps)
    service, probe = _admin(fake_deps)
    provider_id = await _register_validate(service)

    approval = await service.propose_activation(OWNER, provider_id)
    assert approval.status == "pending"
    assert await service.current_provider(OWNER) is None
    assert len(probe.calls) == 1

    activated = await service.decide_activation(OWNER, approval.id, "approve")
    assert activated is not None and activated.status == "active"
    assert activated.selected is False
    assert len(probe.calls) == 2
    assert await service.current_provider(OWNER) is None

    selected = await service.select_active(OWNER, provider_id)
    assert selected.selected is True
    current = await service.current_provider(OWNER)
    assert current is not None and current.id == provider_id and current.selected
    listed = await service.list_metadata(OWNER)
    assert len(listed) == 1 and listed[0].selected

    owner_id = await _owner_id(fake_deps)
    async with fake_deps.session_factory() as session:
        setting = await session.get(Setting, f"owner:{owner_id}:llm.active_provider")
        assert setting is not None and setting.value == provider_id

    await service.clear_selection(OWNER)
    assert await service.current_provider(OWNER) is None


async def test_activation_and_selection_require_owner_and_validated_active_state(
    fake_deps: Any,
) -> None:
    await _store_secret(fake_deps)
    service, probe = _admin(fake_deps)
    candidate = await service.register_candidate(
        OWNER, _metadata(), secret_ref=f"vault://{SECRET_ID}"
    )

    with pytest.raises(PermissionError):
        await service.propose_activation("not-owner", candidate.id)
    with pytest.raises(PermissionError):
        await service.select_active("not-owner", candidate.id)
    with pytest.raises(ProviderAdminError, match="only an approved active"):
        await service.select_active(OWNER, candidate.id)
    assert await service.current_provider(OWNER) is None
    assert probe.calls == []


async def test_rejected_approval_does_not_activate_candidate(fake_deps: Any) -> None:
    await _store_secret(fake_deps)
    service, probe = _admin(fake_deps)
    provider_id = await _register_validate(service)
    approval = await service.propose_activation(OWNER, provider_id)

    result = await service.decide_activation(OWNER, approval.id, "reject")

    assert result is None
    assert await service.current_provider(OWNER) is None
    assert len(probe.calls) == 1
    records = await service.list_metadata(OWNER)
    assert records[0].status == "validated"


async def test_inactive_disable_and_revoke_preserve_secret_and_are_owner_scoped(
    fake_deps: Any,
) -> None:
    await _store_secret(fake_deps)
    service, _ = _admin(fake_deps)
    candidate = await service.register_candidate(
        OWNER, _metadata(), secret_ref=f"vault://{SECRET_ID}"
    )

    disabled = await service.disable(OWNER, candidate.id)
    assert disabled.status == "disabled"
    with pytest.raises(PermissionError):
        await service.revoke("not-owner", candidate.id)
    revoked = await service.revoke(OWNER, candidate.id)
    assert revoked.status == "revoked"

    owner_id = await _owner_id(fake_deps)
    async with fake_deps.session_factory() as session:
        assert (
            await session.scalar(
                select(Setting).where(Setting.key == f"owner:{owner_id}:llm.active_provider")
            )
            is None
        )
        secret = await SecretVault(session, MASTER_KEY).resolve(SECRET_ID, owner_id, "llm_provider")
        assert secret == SECRET_TEXT


async def test_fallback_rollback_requires_owner_and_fresh_approval(fake_deps: Any) -> None:
    await _store_secret(fake_deps)
    service, _ = _admin(fake_deps)
    primary_id = await _register_validate(service, "Primary")
    first_approval = await service.propose_activation(OWNER, primary_id)
    first_active = await service.decide_activation(OWNER, first_approval.id, "approve")
    assert first_active is not None and first_active.status == "active"

    replacement_id = await _register_validate(service, "Replacement")
    replacement_approval = await service.propose_activation(OWNER, replacement_id)
    replacement = await service.decide_activation(OWNER, replacement_approval.id, "approve")
    assert replacement is not None and replacement.status == "active"

    with pytest.raises(PermissionError):
        await service.propose_rollback("not-owner", primary_id)
    with pytest.raises(ProviderAdminError, match="persisted fallback"):
        await service.propose_rollback(OWNER, replacement_id)

    rollback = await service.propose_rollback(OWNER, primary_id)
    assert rollback.status == "pending"
    assert await service.current_provider(OWNER) is None
    restored = await service.decide_activation(OWNER, rollback.id, "approve")
    assert restored is not None and restored.id == primary_id and restored.status == "active"
    assert restored.selected is False
    with pytest.raises(PermissionError):
        await service.select_active("not-owner", primary_id)

    selected = await service.select_active(OWNER, primary_id)
    assert selected.selected is True
    current = await service.current_provider(OWNER)
    assert current is not None and current.id == primary_id


async def test_failed_activation_closes_consumed_approval_truthfully(fake_deps: Any) -> None:
    from core.db.models import Approval

    await _store_secret(fake_deps)
    service, probe = _admin(fake_deps)
    provider_id = await _register_validate(service)
    approval = await service.propose_activation(OWNER, provider_id)
    probe.result = False

    with pytest.raises(ProviderAdminError, match="new proposal is required"):
        await service.decide_activation(OWNER, approval.id, "approve")

    async with fake_deps.session_factory() as session:
        row = await session.get(Approval, approval.id)
        assert row is not None and row.status == "rejected"
    assert await service.current_provider(OWNER) is None
