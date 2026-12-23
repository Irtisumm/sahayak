"""SQLite coverage for durable, one-time capability activation approvals."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select

from apps.capability_admin import (
    CapabilityApprovalError,
    decide_capability_approval,
    propose_integration_activation,
    propose_provider_activation,
    verify_integration_approval,
)
from core.db.models import (
    Approval,
    AuditLog,
    IntegrationConfig,
    ProviderConfig,
    ProviderConfigHistory,
)
from core.models.provider_registry import ActivationProposal
from core.tools.integration_registry import ApprovalProposal

OWNER = "12345"
SECRET_VALUE = "sensitive-test-token"


class _ProviderRegistry:
    def __init__(self, provider_id: str, digest: str, version: int = 1) -> None:
        self.proposal = ActivationProposal(provider_id, digest, version)
        self.activations: list[tuple[Any, str]] = []

    async def propose_activation(self, provider_id: str) -> ActivationProposal:
        assert provider_id == self.proposal.provider_id
        return self.proposal

    async def activate(self, proposal: Any, approved_hash: str) -> str:
        self.activations.append((proposal, approved_hash))
        return "active"


class _IntegrationRegistry:
    def __init__(self, integration_id: str, digest: str, version: int = 1) -> None:
        self.proposal = ApprovalProposal(integration_id, digest, version)
        self.approvals: list[tuple[Any, str, str]] = []

    async def propose_approval(self, integration_id: str, *, owner_id: str) -> ApprovalProposal:
        assert integration_id == self.proposal.integration_id
        assert owner_id
        return self.proposal

    async def approve(self, proposal: Any, *, owner_id: str, approval_token: str) -> str:
        self.approvals.append((proposal, owner_id, approval_token))
        return "active"


async def _make_owner(deps: Any) -> uuid.UUID:
    async with deps.session_factory() as session:
        owner = await deps.auth.ensure_owner(session, telegram_id=OWNER)
        owner_id = owner.id
        await session.commit()
    return cast(uuid.UUID, owner_id)


async def _provider_record(deps: Any, *, state: str = "validated") -> tuple[str, str, int]:
    owner_id = await _make_owner(deps)
    provider_id = uuid.uuid4()
    digest = "a" * 64
    async with deps.session_factory() as session:
        session.add(
            ProviderConfig(
                id=provider_id,
                name="Primary",
                display_name="Primary",
                provider="custom",
                provider_type="custom",
                base_url="https://provider.example.com/v1",
                model="sample/model",
                auth_method="none",
                secret_id=None,
                capabilities=["chat"],
                context_window_tokens=4096,
                max_output_tokens=1024,
                timeout_seconds=30,
                max_concurrency=1,
                price_input_per_million=0.1,
                price_output_per_million=0.2,
                price_currency="USD",
                price_verified=True,
                price_reviewed_at=None,
                lifecycle_state=state,
                fallback_order=0,
                config_hash=digest,
                config_version=1,
                validation_status="valid",
                validated_at=None,
                validation_result={},
                health_status="healthy",
                owner_id=owner_id,
            )
        )
        session.add(
            ProviderConfigHistory(
                provider_config_id=provider_id,
                safe_metadata={"pricing": {"reviewed_by": "owner"}},
                action="registered",
                config_hash=digest,
                config_version=1,
            )
        )
        await session.commit()
    return str(provider_id), digest, 1


async def _integration_record(deps: Any) -> tuple[str, str, int]:
    owner_id = await _make_owner(deps)
    integration_id = uuid.uuid4()
    digest = "b" * 64
    async with deps.session_factory() as session:
        session.add(
            IntegrationConfig(
                id=integration_id,
                name="Inventory",
                display_name="Inventory",
                integration_type="api",
                provider=None,
                provider_config_id=None,
                base_url="https://integration.example.com",
                auth_method="none",
                secret_id=None,
                capabilities=["read"],
                selected_operations=["getItem"],
                permissions=["read"],
                limits={"timeout_seconds": 5},
                approval_required=True,
                timeout_seconds=5,
                max_concurrency=1,
                lifecycle_state="inactive",
                fallback_order=None,
                config_hash=digest,
                config_version=1,
                validation_status="unvalidated",
                health_status="unknown",
                owner_id=owner_id,
            )
        )
        await session.commit()
    return str(integration_id), digest, 1


async def _approval_row(deps: Any, approval_id: str) -> Approval:
    async with deps.session_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row is not None
        return cast(Approval, row)


async def test_owner_denial_and_approval_exact_hash_binding(fake_deps: Any) -> None:
    provider_id, digest, version = await _provider_record(fake_deps)
    registry = _ProviderRegistry(provider_id, digest, version)
    with pytest.raises(PermissionError):
        await propose_provider_activation(fake_deps, "999", provider_id, registry)
    approval = await propose_provider_activation(fake_deps, OWNER, provider_id, registry)
    assert approval.status == "pending"
    assert approval.payload == {
        "action": "capability.provider_activation",
        "owner_id": approval.payload["owner_id"],
        "target_id": provider_id,
        "config_hash": digest,
        "version": version,
        "target_digest": approval.payload["target_digest"],
    }
    result = await decide_capability_approval(
        fake_deps, OWNER, approval.id, "approve", provider_registry=registry
    )
    assert result == "active"
    assert len(registry.activations) == 1
    assert registry.activations[0][1] == digest


async def test_proposal_does_not_activate_and_raw_secret_is_not_accepted(fake_deps: Any) -> None:
    provider_id, digest, version = await _provider_record(fake_deps)
    provider_registry = _ProviderRegistry(provider_id, digest, version)
    approval = await propose_provider_activation(fake_deps, OWNER, provider_id, provider_registry)
    assert provider_registry.activations == []
    assert SECRET_VALUE not in approval.summary
    assert SECRET_VALUE not in repr(approval.payload)

    owner_id = await _make_owner(fake_deps)
    async with fake_deps.session_factory() as session:
        session.add(
            ProviderConfig(
                id=uuid.uuid4(),
                name="Raw credential",
                display_name="Raw credential",
                provider="custom",
                provider_type="custom",
                base_url="https://provider.example.com/v1",
                model="sample/model",
                auth_method="secret_ref",
                secret_id=SECRET_VALUE,
                capabilities=["chat"],
                context_window_tokens=4096,
                max_output_tokens=1024,
                timeout_seconds=30,
                max_concurrency=1,
                price_input_per_million=0.1,
                price_output_per_million=0.2,
                price_currency="USD",
                price_verified=True,
                lifecycle_state="validated",
                fallback_order=0,
                config_hash="c" * 64,
                config_version=1,
                validation_status="valid",
                health_status="healthy",
                owner_id=owner_id,
            )
        )
        await session.commit()
    async with fake_deps.session_factory() as session:
        raw_row = (
            await session.scalars(
                select(ProviderConfig).where(ProviderConfig.name == "Raw credential")
            )
        ).one()
    raw_registry = _ProviderRegistry(str(raw_row.id), raw_row.config_hash, raw_row.config_version)
    with pytest.raises(CapabilityApprovalError, match="vault secret reference"):
        await propose_provider_activation(fake_deps, OWNER, str(raw_row.id), raw_registry)


async def test_stale_replay_and_expiry_are_rejected(fake_deps: Any) -> None:
    provider_id, digest, version = await _provider_record(fake_deps)
    registry = _ProviderRegistry(provider_id, digest, version)
    approval = await propose_provider_activation(fake_deps, OWNER, provider_id, registry)
    registry.proposal = ActivationProposal(provider_id, "d" * 64, version)
    with pytest.raises(CapabilityApprovalError, match="changed"):
        await decide_capability_approval(
            fake_deps, OWNER, approval.id, "approve", provider_registry=registry
        )
    assert registry.activations == []
    with pytest.raises(CapabilityApprovalError, match="unavailable"):
        await decide_capability_approval(
            fake_deps, OWNER, approval.id, "approve", provider_registry=registry
        )

    fresh = await propose_provider_activation(
        fake_deps, OWNER, provider_id, _ProviderRegistry(provider_id, digest, version)
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Approval, fresh.id)
        assert row is not None
        row.expires_at = row.expires_at - timedelta(hours=1)
        await session.commit()
    with pytest.raises(CapabilityApprovalError, match="expired"):
        await decide_capability_approval(
            fake_deps,
            OWNER,
            fresh.id,
            "approve",
            provider_registry=_ProviderRegistry(provider_id, digest, version),
        )
    expired = await _approval_row(fake_deps, fresh.id)
    assert expired.status == "expired"


async def test_integration_approval_verifier_and_audit_redaction(fake_deps: Any) -> None:
    integration_id, digest, version = await _integration_record(fake_deps)
    registry = _IntegrationRegistry(integration_id, digest, version)
    approval = await propose_integration_activation(
        fake_deps,
        OWNER,
        integration_id,
        registry,
    )
    assert approval.status == "pending"
    assert SECRET_VALUE not in approval.summary
    assert SECRET_VALUE not in repr(approval.payload)

    result = await decide_capability_approval(
        fake_deps, OWNER, approval.id, "approve", integration_registry=registry
    )
    assert result == "active"
    assert registry.approvals == [(registry.proposal, registry.approvals[0][1], approval.id)]
    assert await verify_integration_approval(
        fake_deps,
        owner_id=registry.approvals[0][1],
        integration_id=integration_id,
        config_hash=digest,
        approval_token=approval.id,
    )
    assert not await verify_integration_approval(
        fake_deps,
        owner_id=registry.approvals[0][1],
        integration_id=integration_id,
        config_hash="f" * 64,
        approval_token=approval.id,
    )
    async with fake_deps.session_factory() as session:
        audit = (await session.scalars(select(AuditLog))).all()
    assert {item.action for item in audit} >= {
        "capability.integration_activation.proposed",
        "capability.approval.approved",
    }
    assert SECRET_VALUE not in repr([(item.action, item.target, item.details) for item in audit])


async def test_reject_is_atomic_and_never_activates(fake_deps: Any) -> None:
    provider_id, digest, version = await _provider_record(fake_deps)
    registry = _ProviderRegistry(provider_id, digest, version)
    approval = await propose_provider_activation(fake_deps, OWNER, provider_id, registry)
    assert (
        await decide_capability_approval(
            fake_deps, OWNER, approval.id, "reject", provider_registry=registry
        )
        is None
    )
    assert registry.activations == []
    assert (await _approval_row(fake_deps, approval.id)).status == "rejected"
