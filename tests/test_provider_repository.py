"""Async SQLAlchemy tests for provider persistence and safe metadata history."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.db.base import Base
from core.db.models import ProviderConfig as ProviderConfigRow
from core.db.models import ProviderConfigHistory, User
from core.models.provider_registry import (
    ConcurrentProviderUpdate,
    PricingMetadata,
    ProviderConfig,
    canonical_config_hash,
)
from core.models.provider_repository import ProviderRepository, ProviderRepositoryError

OWNER = uuid.UUID("bedc87db-4bd1-4568-a86b-8fe36842a1fc")
OTHER = uuid.UUID("e019139b-7b1f-4ee3-90be-8cbd1b685b9f")


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(id=OWNER, display_name="Owner", role="owner"),
                User(id=OTHER, display_name="Other", role="member"),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


def _provider(
    provider_id: str | None = None, *, secret_ref: str | None = "vault://team/key"
) -> ProviderConfig:
    return ProviderConfig(
        id=provider_id or str(uuid.uuid4()),
        name="Primary",
        provider_type="llm",
        base_url="https://api.example.com/v1",
        model_id="gpt-4o-mini",
        auth_method="secret_ref" if secret_ref else "none",
        secret_id=secret_ref,
        capabilities=("chat",),
        context_window=8192,
        max_output_tokens=1024,
        timeout_seconds=3.141592653589793,
        concurrency_limit=2,
        pricing=PricingMetadata(0.15, 0.60, "owner", datetime(2026, 1, 1, tzinfo=UTC)),
        config_hash="",
        version=1,
    )


async def test_add_get_and_list_map_uuid_and_orm_field_names(db_session: AsyncSession) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    async with repo.transaction():
        await repo.add(provider)

    row = await db_session.get(ProviderConfigRow, uuid.UUID(provider.id))
    assert row is not None
    assert row.model == provider.model_id
    assert row.provider == provider.provider_type
    assert row.lifecycle_state == "registered"
    assert row.secret_id == "team/key"
    assert row.timeout_seconds == 3.141592653589793
    assert row.config_hash == canonical_config_hash(provider)
    assert row.pricing_model == "token"
    assert row.fixed_cost_usd is None
    assert row.included_input_tokens is None
    assert row.included_output_tokens is None

    stored = await repo.get(provider.id)
    assert stored is not None
    assert stored.model_id == provider.model_id
    assert stored.secret_id == "vault://team/key"
    assert stored.status == "registered"
    assert stored.timeout_seconds == 3.141592653589793
    assert canonical_config_hash(stored) == canonical_config_hash(provider)
    assert [item.id for item in await repo.list()] == [provider.id]


@pytest.mark.parametrize("bad_id", ["p-1", "", "0" * 32, "../not-a-uuid"])
async def test_invalid_service_ids_are_rejected_without_query(
    db_session: AsyncSession, bad_id: str
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    with pytest.raises(ProviderRepositoryError, match="UUID"):
        await repo.get(bad_id)


async def test_repository_is_owner_scoped(db_session: AsyncSession) -> None:
    provider = _provider()
    await ProviderRepository(db_session, OWNER).add(provider)
    assert await ProviderRepository(db_session, OTHER).get(provider.id) is None
    assert await ProviderRepository(db_session, OTHER).list() == ()


async def test_history_stores_safe_metadata_and_tracks_updates(db_session: AsyncSession) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider(secret_ref="secret://private/token-id")
    await repo.add(provider)
    updated = replace(provider, status="validated", version=2, validated_at=datetime.now(UTC))
    await repo.update(updated)

    history = list((await db_session.scalars(select(ProviderConfigHistory))).all())
    assert [item.config_version for item in history] == [1, 2]
    assert all("private/token-id" not in repr(item.safe_metadata) for item in history)
    assert all("credential" not in repr(item.safe_metadata).lower() for item in history)
    assert history[0].safe_metadata["secret_ref_scheme"] == "secret"
    assert history[0].safe_metadata["pricing"] == {
        "pricing_model": "token",
        "accounting_model": "token",
        "input_per_million_usd": 0.15,
        "output_per_million_usd": 0.6,
        "fixed_cost_usd": None,
        "included_input_tokens": None,
        "included_output_tokens": None,
        "reviewed_by": "owner",
        "reviewed_at": "2026-01-01T00:00:00+00:00",
        "approved": True,
    }
    assert (await repo.get(provider.id)).status == "validated"  # type: ignore[union-attr]


async def test_get_snapshot_reconstructs_owner_scoped_historical_config(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    original_hash = canonical_config_hash(provider)
    changed = replace(provider, name="Renamed", version=2)
    await repo.update(changed)

    snapshot = await repo.get_snapshot(provider.id, 1, original_hash)

    assert snapshot is not None
    assert snapshot.version == 1
    assert snapshot.name == "Primary"
    assert snapshot.secret_id == "vault://team/key"
    assert canonical_config_hash(snapshot) == original_hash
    assert (
        await ProviderRepository(db_session, OTHER).get_snapshot(provider.id, 1, original_hash)
        is None
    )


async def test_get_snapshot_returns_none_for_unknown_version(db_session: AsyncSession) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)

    assert await repo.get_snapshot(provider.id, 9, "a" * 64) is None


async def test_get_snapshot_rejects_hash_mismatch(db_session: AsyncSession) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)

    with pytest.raises(ProviderRepositoryError, match="fingerprint"):
        await repo.get_snapshot(provider.id, 1, "a" * 64)


async def test_get_snapshot_fails_closed_when_provider_is_revoked(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    digest = canonical_config_hash(provider)
    row = await db_session.get(ProviderConfigRow, uuid.UUID(provider.id))
    assert row is not None
    row.lifecycle_state = "revoked"
    await db_session.commit()

    with pytest.raises(ProviderRepositoryError, match="revoked"):
        await repo.get_snapshot(provider.id, 1, digest)


async def test_historical_snapshot_is_reconstructed_and_fingerprint_verified(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    original = _provider()
    await repo.add(original)
    changed = replace(original, name="Renamed", version=2)
    await repo.update(changed, expected_version=1)

    history = list(
        (
            await db_session.scalars(
                select(ProviderConfigHistory)
                .where(ProviderConfigHistory.provider_config_id == uuid.UUID(original.id))
                .order_by(ProviderConfigHistory.config_version)
            )
        ).all()
    )
    pinned = await repo.get_snapshot(original.id, 1, history[0].config_hash)

    assert pinned is not None
    assert pinned.name == original.name
    assert pinned.version == 1
    assert canonical_config_hash(pinned) == history[0].config_hash
    assert pinned.secret_id == original.secret_id


async def test_historical_snapshot_returns_none_for_missing_provider_or_version(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    digest = canonical_config_hash(provider)

    assert await repo.get_snapshot(str(uuid.uuid4()), 1, digest) is None
    assert await repo.get_snapshot(provider.id, 2, digest) is None


async def test_historical_snapshot_rejects_hash_mismatch(db_session: AsyncSession) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)

    with pytest.raises(ProviderRepositoryError, match="fingerprint"):
        await repo.get_snapshot(provider.id, 1, "0" * 64)


async def test_historical_snapshot_fails_closed_for_revoked_provider(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    digest = canonical_config_hash(provider)
    await repo.update(replace(provider, status="revoked", version=2), expected_version=1)

    with pytest.raises(ProviderRepositoryError, match="revoked"):
        await repo.get_snapshot(provider.id, 1, digest)


async def test_historical_snapshot_rejects_incomplete_history_metadata(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    history = await db_session.scalar(select(ProviderConfigHistory))
    assert history is not None
    history.safe_metadata = {"name": provider.name}
    await db_session.commit()

    with pytest.raises(ProviderRepositoryError, match="pricing metadata"):
        await repo.get_snapshot(provider.id, 1, canonical_config_hash(provider))


async def test_auth_constraints_and_transition_literals_are_checked(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    for provider in (
        replace(_provider(), auth_method="none"),
        replace(_provider(), auth_method="secret_ref", secret_id="not-a-uri"),
        replace(_provider(), status="draft"),  # type: ignore[arg-type]
    ):
        with pytest.raises(ProviderRepositoryError):
            await repo.add(provider)


async def test_update_requires_increasing_version_and_missing_row_is_safe(
    db_session: AsyncSession,
) -> None:
    repo = ProviderRepository(db_session, OWNER)
    provider = _provider()
    await repo.add(provider)
    with pytest.raises(ProviderRepositoryError, match="increase"):
        await repo.update(replace(provider, name="Changed"))
    missing = replace(_provider(), id=str(uuid.uuid4()))
    from core.models.provider_registry import ProviderNotFound

    with pytest.raises(ProviderNotFound):
        await repo.update(missing)


async def test_separate_sessions_serialize_activation_and_reject_stale_cas(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "provider-concurrency.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    first = _provider()
    second = replace(_provider(), name="Secondary")
    async with factory() as session:
        session.add(User(id=OWNER, display_name="Owner", role="owner"))
        await session.commit()
        repo = ProviderRepository(session, OWNER)
        for provider in (first, second):
            await repo.add(provider)
            await repo.update(
                replace(
                    provider,
                    status="validated",
                    version=2,
                    validated_at=datetime.now(UTC),
                ),
                expected_version=1,
            )
        await session.commit()

    async with factory() as first_session, factory() as second_session:
        first_repo = ProviderRepository(first_session, OWNER)
        second_repo = ProviderRepository(second_session, OWNER)
        first_snapshot = await first_repo.get(first.id)
        second_snapshot = await second_repo.get(first.id)
        assert first_snapshot is not None and second_snapshot is not None
        changed = replace(first_snapshot, name="Changed", version=first_snapshot.version + 1)
        await first_repo.update(changed, expected_version=first_snapshot.version)
        await first_session.commit()
        with pytest.raises(ConcurrentProviderUpdate):
            await second_repo.update(
                replace(second_snapshot, name="Stale", version=second_snapshot.version + 1),
                expected_version=second_snapshot.version,
            )
        await second_session.rollback()

    first_has_lock = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def activate(provider_id: str, *, wait_before_switch: bool) -> None:
        async with factory() as session:
            repo = ProviderRepository(session, OWNER)
            async with repo.activation_transaction():
                if wait_before_switch:
                    first_has_lock.set()
                    await release_first.wait()
                else:
                    second_started.set()
                records = await repo.list()
                active = [item for item in records if item.status == "active"]
                for previous in active:
                    await repo.update(
                        replace(previous, status="fallback", version=previous.version + 1),
                        expected_version=previous.version,
                    )
                target = await repo.get(provider_id)
                assert target is not None
                await repo.update(
                    replace(target, status="active", version=target.version + 1),
                    expected_version=target.version,
                )
            await session.commit()

    first_task = asyncio.create_task(activate(first.id, wait_before_switch=True))
    await first_has_lock.wait()
    second_task = asyncio.create_task(activate(second.id, wait_before_switch=False))
    await asyncio.sleep(0.05)
    assert second_started.is_set() is False
    release_first.set()
    await asyncio.gather(first_task, second_task)

    async with factory() as session:
        active_rows = list(
            (
                await session.scalars(
                    select(ProviderConfigRow).where(
                        ProviderConfigRow.owner_id == OWNER,
                        ProviderConfigRow.lifecycle_state == "active",
                    )
                )
            ).all()
        )
        assert len(active_rows) == 1
        assert active_rows[0].id == uuid.UUID(second.id)
    await engine.dispose()
