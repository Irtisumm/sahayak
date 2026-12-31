"""Focused coverage for durable owner-scoped capability grants."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from core.db.models import AuditLog, Setting
from core.security.capability_grants import (
    CapabilityGrantDenied,
    CapabilityGrantError,
    CapabilityGrantService,
    ProviderGrantScope,
    _immutable_hash,
)

OWNER_ACTOR = "12345"
OTHER_ACTOR = "99999"


async def _owner_id(deps: Any) -> uuid.UUID:
    async with deps.session_factory() as session:
        owner = await deps.auth.ensure_owner(session, telegram_id=OWNER_ACTOR)
        await session.commit()
        return uuid.UUID(str(owner.id))


async def test_grant_resolution_is_owner_scoped_exact_and_inspectable(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant(
        OWNER_ACTOR,
        capability="browser",
        operation="navigate",
        ttl=timedelta(hours=1),
        domains=["Example.COM", "example.com."],
        request_limit=2,
        cost_limit=1.25,
    )

    assert grant.owner_id == str(owner)
    assert grant.domains == ("example.com",)
    assert grant.requests_used == 0
    with pytest.raises(PermissionError):
        await service.grant(
            OTHER_ACTOR,
            capability="browser",
            operation="navigate",
            ttl=timedelta(minutes=5),
        )
    with pytest.raises(CapabilityGrantDenied):
        await service.resolve(
            uuid.uuid4(),
            grant.grant_id,
            capability="browser",
            operation="navigate",
            domain="example.com",
        )
    with pytest.raises(CapabilityGrantDenied):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="browser",
            operation="Navigate",
            domain="example.com",
        )
    with pytest.raises(CapabilityGrantDenied):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="browser",
            operation="navigate",
            domain="other.example.com",
        )

    used = await service.resolve(
        owner,
        grant.grant_id,
        capability="browser",
        operation="navigate",
        domain="EXAMPLE.com.",
        cost=0.5,
    )
    assert used.requests_used == 1
    assert used.cost_used == 0.5
    listed = await service.list_metadata(OWNER_ACTOR)
    assert [item.grant_id for item in listed] == [grant.grant_id]
    async with fake_deps.session_factory() as session:
        row = await session.get(Setting, f"capability-grant:{owner}:{grant.grant_id}")
        audits = (await session.scalars(select(AuditLog))).all()
    assert row is not None
    assert set(row.value) == {
        "version",
        "grant_id",
        "owner_id",
        "capability",
        "operation",
        "issued_at",
        "expires_at",
        "persistent",
        "domains",
        "request_limit",
        "cost_limit",
        "immutable_hash",
        "requests_used",
        "cost_used",
        "revoked_at",
    }
    assert [entry.action for entry in audits] == [
        "capability.grant.created",
        "capability.grant.used",
    ]
    assert all("example.com" not in str(entry.details) for entry in audits)


async def test_provider_scope_covers_each_step_without_repeated_grants(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant_provider_scope(
        OWNER_ACTOR,
        ProviderGrantScope.REGISTER_METADATA,
        ttl=timedelta(hours=2),
        request_limit=3,
    )
    assert grant.capability == "provider"
    assert grant.operation == "register_metadata"
    assert grant.cost_limit == 0.0

    # A single owner-authorized scoped grant covers multiple metadata registrations.
    first = await service.authorize_provider_scope(
        owner, grant.grant_id, ProviderGrantScope.REGISTER_METADATA
    )
    second = await service.authorize_provider_scope(owner, grant.grant_id, "register_metadata")
    assert (first.requests_used, second.requests_used) == (1, 2)
    with pytest.raises(CapabilityGrantDenied, match="does not cover"):
        await service.authorize_provider_scope(
            owner, grant.grant_id, ProviderGrantScope.VALIDATE_SYNTHETIC
        )
    last = await service.authorize_provider_scope(
        owner, grant.grant_id, ProviderGrantScope.REGISTER_METADATA
    )
    assert last.requests_used == 3
    with pytest.raises(CapabilityGrantDenied, match="request limit"):
        await service.authorize_provider_scope(
            owner, grant.grant_id, ProviderGrantScope.REGISTER_METADATA
        )

    listed = await service.list_metadata(OWNER_ACTOR)
    assert len(listed) == 1
    assert listed[0].grant_id == grant.grant_id
    with pytest.raises(CapabilityGrantDenied, match="unavailable"):
        await service.authorize_provider_scope(
            uuid.uuid4(), grant.grant_id, ProviderGrantScope.REGISTER_METADATA
        )


async def test_provider_persistent_grant_is_inspectable_bounded_and_revocable(
    fake_deps: Any,
) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant_provider_scope(
        OWNER_ACTOR,
        ProviderGrantScope.VALIDATE_SYNTHETIC,
        persistent=True,
        request_limit=2,
    )
    assert grant.persistent is True
    assert grant.expires_at is None
    assert grant.request_limit == 2
    await service.authorize_provider_scope(
        owner, grant.grant_id, ProviderGrantScope.VALIDATE_SYNTHETIC
    )
    with pytest.raises(PermissionError):
        await service.revoke(OTHER_ACTOR, grant.grant_id)
    assert await service.revoke(OWNER_ACTOR, grant.grant_id) is True
    with pytest.raises(CapabilityGrantDenied, match="revoked"):
        await service.authorize_provider_scope(
            owner, grant.grant_id, ProviderGrantScope.VALIDATE_SYNTHETIC
        )
    listed = await service.list_metadata(OWNER_ACTOR)
    assert listed[0].revoked_at is not None


async def test_provider_scope_expiry_and_invalid_unbounded_requests_fail_closed(
    fake_deps: Any,
) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    with pytest.raises(CapabilityGrantError, match="request limit"):
        await service.grant_provider_scope(
            OWNER_ACTOR,
            ProviderGrantScope.REGISTER_METADATA,
            persistent=True,
        )
    with pytest.raises(CapabilityGrantError, match="must not specify a TTL"):
        await service.grant_provider_scope(
            OWNER_ACTOR,
            ProviderGrantScope.REGISTER_METADATA,
            persistent=True,
            ttl=timedelta(hours=1),
            request_limit=1,
        )

    grant = await service.grant_provider_scope(
        OWNER_ACTOR,
        ProviderGrantScope.VALIDATE_SYNTHETIC,
        ttl=timedelta(minutes=2),
        request_limit=2,
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Setting, f"capability-grant:{owner}:{grant.grant_id}")
        assert row is not None
        record = dict(row.value)
        immutable = {
            key: record[key]
            for key in (
                "version",
                "grant_id",
                "owner_id",
                "capability",
                "operation",
                "issued_at",
                "expires_at",
                "persistent",
                "domains",
                "request_limit",
                "cost_limit",
            )
        }
        record["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        immutable["expires_at"] = record["expires_at"]
        record["immutable_hash"] = _immutable_hash(immutable)
        row.value = record
        await session.commit()
    with pytest.raises(CapabilityGrantDenied, match="expired"):
        await service.authorize_provider_scope(
            owner, grant.grant_id, ProviderGrantScope.VALIDATE_SYNTHETIC
        )


async def test_provider_grants_never_authorize_activation_or_new_costs(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant_provider_scope(
        OWNER_ACTOR,
        ProviderGrantScope.ACTIVATION_APPROVAL,
        ttl=timedelta(minutes=5),
        request_limit=1,
    )
    await service.authorize_provider_scope(
        owner, grant.grant_id, ProviderGrantScope.ACTIVATION_APPROVAL
    )
    with pytest.raises(CapabilityGrantError, match="scope is invalid"):
        await service.authorize_provider_scope(owner, grant.grant_id, "activate_provider")
    with pytest.raises(CapabilityGrantDenied, match="does not cover"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="provider",
            operation="activate_provider",
        )
    with pytest.raises(CapabilityGrantDenied, match="new costs"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="provider",
            operation="propose_activation_approval",
            cost=0.01,
        )


async def test_expiry_domain_request_and_cost_bounds_fail_closed(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant(
        OWNER_ACTOR,
        capability="http",
        operation="read",
        ttl=timedelta(seconds=1),
        domains=["api.example.com"],
        request_limit=1,
        cost_limit=0.75,
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Setting, f"capability-grant:{owner}:{grant.grant_id}")
        assert row is not None
        record = dict(row.value)
        immutable = {
            key: record[key]
            for key in (
                "version",
                "grant_id",
                "owner_id",
                "capability",
                "operation",
                "issued_at",
                "expires_at",
                "persistent",
                "domains",
                "request_limit",
                "cost_limit",
            )
        }
        record["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        immutable["expires_at"] = record["expires_at"]
        record["immutable_hash"] = _immutable_hash(immutable)
        row.value = record
        await session.commit()
    with pytest.raises(CapabilityGrantDenied, match="expired"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="http",
            operation="read",
            domain="api.example.com",
        )

    live = await service.grant(
        OWNER_ACTOR,
        capability="http",
        operation="read",
        ttl=timedelta(minutes=5),
        domains=["api.example.com"],
        request_limit=1,
        cost_limit=0.75,
    )
    with pytest.raises(CapabilityGrantDenied, match="cost limit"):
        await service.resolve(
            owner,
            live.grant_id,
            capability="http",
            operation="read",
            domain="api.example.com",
            cost=0.76,
        )
    await service.resolve(
        owner,
        live.grant_id,
        capability="http",
        operation="read",
        domain="api.example.com",
        cost=0.75,
    )
    with pytest.raises(CapabilityGrantDenied, match="request limit"):
        await service.resolve(
            owner,
            live.grant_id,
            capability="http",
            operation="read",
            domain="api.example.com",
        )


async def test_revoke_is_immediate_and_owner_only(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant(
        OWNER_ACTOR,
        capability="filesystem",
        operation="read_file",
        ttl=timedelta(minutes=5),
    )
    with pytest.raises(PermissionError):
        await service.revoke(OTHER_ACTOR, grant.grant_id)
    assert await service.revoke(OWNER_ACTOR, grant.grant_id) is True
    assert await service.revoke(OWNER_ACTOR, grant.grant_id) is False
    listed = await service.list_metadata(OWNER_ACTOR)
    assert listed[0].revoked_at is not None
    with pytest.raises(CapabilityGrantDenied, match="revoked"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="filesystem",
            operation="read_file",
        )


async def test_concurrent_resolve_enforces_single_request_and_replay_fails(
    fake_deps: Any,
) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant(
        OWNER_ACTOR,
        capability="storage",
        operation="write",
        ttl=timedelta(minutes=5),
        request_limit=1,
    )

    async def consume() -> bool:
        try:
            await service.resolve(
                owner,
                grant.grant_id,
                capability="storage",
                operation="write",
            )
            return True
        except CapabilityGrantDenied:
            return False

    second_service = CapabilityGrantService(fake_deps)

    async def consume_second_service() -> bool:
        try:
            await second_service.resolve(
                owner,
                grant.grant_id,
                capability="storage",
                operation="write",
            )
            return True
        except CapabilityGrantDenied:
            return False

    outcomes = await asyncio.gather(consume(), consume_second_service())
    assert sum(outcomes) == 1
    with pytest.raises(CapabilityGrantDenied, match="request limit"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="storage",
            operation="write",
        )


async def test_immutable_fields_are_hash_bound(fake_deps: Any) -> None:
    owner = await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    grant = await service.grant(
        OWNER_ACTOR,
        capability="http",
        operation="read",
        ttl=timedelta(minutes=5),
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Setting, f"capability-grant:{owner}:{grant.grant_id}")
        assert row is not None
        row.value = {**row.value, "operation": "write"}
        await session.commit()
    with pytest.raises(CapabilityGrantDenied, match="unavailable"):
        await service.resolve(
            owner,
            grant.grant_id,
            capability="http",
            operation="write",
        )


async def test_invalid_scope_and_lifetime_are_rejected(fake_deps: Any) -> None:
    await _owner_id(fake_deps)
    service = CapabilityGrantService(fake_deps)
    for ttl in (timedelta(0), timedelta(days=31)):
        with pytest.raises(CapabilityGrantError):
            await service.grant(
                OWNER_ACTOR,
                capability="*",
                operation="read",
                ttl=ttl,
            )
    with pytest.raises(CapabilityGrantError):
        await service.grant(
            OWNER_ACTOR,
            capability="http",
            operation="read",
            ttl=timedelta(minutes=1),
            domains=["https://example.com/path"],
        )
