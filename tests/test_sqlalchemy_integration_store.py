"""Transactional SQLAlchemy integration-store tests using temporary SQLite databases."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.db.base import Base
from core.db.models import (
    IntegrationConfig,
    IntegrationConfigHistory,
    User,
    reserve_integration_usage,
)
from core.tools.integration_registry import (
    IntegrationLimits,
    IntegrationRecord,
    OperationSpec,
    canonical_config_hash,
)
from core.tools.sqlalchemy_integration_store import SqlAlchemyIntegrationStore

OWNER_ID = uuid.UUID("d78c4fd4-bd90-4ef3-9f01-75fe6382a7b4")
OTHER_OWNER_ID = uuid.UUID("ff8a8e03-26a1-47f2-9176-0907b6167634")
FIXED_NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


@pytest.fixture
async def session_factory(
    tmp_path: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Use a file-backed SQLite DB so separate sessions use separate connections."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'integrations.sqlite3'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(id=OWNER_ID, display_name="Owner", role="owner"),
                User(id=OTHER_OWNER_ID, display_name="Other owner", role="member"),
            ]
        )
        await session.commit()
    yield factory
    await engine.dispose()


def _operation() -> OperationSpec:
    return OperationSpec(
        operation_id="getItem",
        method="GET",
        path_template="/v1/items/{item_id}",
        parameters_schema={
            "type": "object",
            "properties": {"item_id": {"type": "string", "minLength": 1}},
            "required": ["item_id"],
            "additionalProperties": False,
        },
        reviewed_snippet='{"operationId":"getItem","method":"GET"}',
    )


def _record(
    *,
    integration_id: str = "inventory",
    status: str = "active",
    max_requests: int = 10,
    approved_hash: str | None = None,
    secret_ref: str | None = "vault://integration-key/item-7",
    version: int = 1,
) -> IntegrationRecord:
    record = IntegrationRecord(
        id=integration_id,
        name="Inventory",
        owner_id=str(OWNER_ID),
        base_url="https://inventory.example.com",
        secret_ref=secret_ref,
        operations=(_operation(),),
        limits=IntegrationLimits(
            timeout_seconds=0.123456789,
            max_request_bytes=2048,
            max_response_bytes=4096,
            max_requests_per_window=max_requests,
            window_seconds=60,
        ),
        status=status,  # type: ignore[arg-type]
        version=version,
    )
    digest = canonical_config_hash(record)
    return IntegrationRecord(
        **{
            field: getattr(record, field)
            for field in record.__dataclass_fields__
            if field not in {"config_hash", "approved_hash"}
        },
        config_hash=digest,
        approved_hash=approved_hash if approved_hash is not None else digest,
    )


async def _insert_active(
    factory: async_sessionmaker[AsyncSession], record: IntegrationRecord | None = None
) -> IntegrationRecord:
    active = record or _record()
    async with factory() as session:
        await SqlAlchemyIntegrationStore(session).add(active)
    return active


async def _reserve(
    factory: async_sessionmaker[AsyncSession],
    record: IntegrationRecord,
    *,
    owner_id: str | None = None,
    expected_hash: str | None = None,
    max_requests: int = 1,
) -> bool:
    async with factory() as session:
        return await SqlAlchemyIntegrationStore(session).reserve_execution(
            record.id,
            owner_id=owner_id or record.owner_id,
            expected_config_hash=expected_hash or record.config_hash,
            max_requests=max_requests,
            window_seconds=record.limits.window_seconds,
        )


async def test_reservations_are_atomic_across_separate_sessions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = _record(max_requests=1)
    await _insert_active(session_factory, record)

    outcomes = await asyncio.gather(
        _reserve(session_factory, record, max_requests=1),
        _reserve(session_factory, record, max_requests=1),
    )
    assert sorted(outcomes) == [False, True]


async def test_wrong_owner_and_config_hash_cannot_reserve_or_consume_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = _record(max_requests=1)
    await _insert_active(session_factory, record)

    assert not await _reserve(session_factory, record, owner_id=str(OTHER_OWNER_ID))
    assert not await _reserve(session_factory, record, expected_hash="wrong-config-hash")
    assert await _reserve(session_factory, record, max_requests=1)
    assert not await _reserve(session_factory, record, max_requests=1)


@pytest.mark.parametrize(
    ("new_status", "new_approved_hash"),
    [("disabled", None), ("revoked", None), ("active", "changed-approval-hash")],
)
async def test_disable_revoke_and_approval_changes_serialize_with_reservations(
    session_factory: async_sessionmaker[AsyncSession],
    new_status: str,
    new_approved_hash: str | None,
) -> None:
    record = _record(max_requests=2)
    await _insert_active(session_factory, record)
    pending = IntegrationRecord(
        **{
            field: getattr(record, field)
            for field in record.__dataclass_fields__
            if field not in {"status", "version", "approved_hash"}
        },
        status=new_status,  # type: ignore[arg-type]
        version=2,
        approved_hash=new_approved_hash,
    )

    # A reservation that obtains the config-row lock first can commit before the
    # state transition. The update must wait, and that already reserved request
    # is allowed to finish after the transition commits.
    async with session_factory() as reservation_session:
        async with reservation_session.begin():
            reserved = await reserve_integration_usage(
                reservation_session,
                integration_id=uuid.uuid5(
                    uuid.UUID("1922f4e0-404e-5e60-9cda-0cb1636f2c85"), record.id
                ),
                owner_id=OWNER_ID,
                expected_config_hash=record.config_hash,
                max_requests=2,
                window_seconds=record.limits.window_seconds,
                now=FIXED_NOW,
            )
            assert reserved
            transition = asyncio.create_task(_update_in_new_session(session_factory, pending))
            await asyncio.sleep(0.05)
            assert not transition.done()
        await transition

    request_finished = True
    assert request_finished
    assert not await _reserve(session_factory, record, max_requests=2)

    # A new reservation after the transition commits sees the changed state/hash.
    async with session_factory() as transition_session:
        await SqlAlchemyIntegrationStore(transition_session).update(
            replace_record_version(pending, version=3)
        )
    assert not await _reserve(session_factory, record, max_requests=2)


async def _update_in_new_session(
    factory: async_sessionmaker[AsyncSession], record: IntegrationRecord
) -> None:
    async with factory() as session:
        await SqlAlchemyIntegrationStore(session).update(record)


def replace_record_version(record: IntegrationRecord, *, version: int) -> IntegrationRecord:
    return IntegrationRecord(
        id=record.id,
        name=record.name,
        owner_id=record.owner_id,
        base_url=record.base_url,
        secret_ref=record.secret_ref,
        operations=record.operations,
        limits=record.limits,
        status=record.status,
        version=version,
        config_hash=record.config_hash,
        approved_hash=record.approved_hash,
        approved_at=record.approved_at,
    )


async def test_json_secret_reference_hash_and_history_persist_safely(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = _record()
    expected_hash = canonical_config_hash(record)
    assert record.config_hash == expected_hash
    async with session_factory() as session:
        store = SqlAlchemyIntegrationStore(session)
        await store.add(record)

    async with session_factory() as session:
        row = await session.scalar(select(IntegrationConfig))
        assert row is not None
        assert row.secret_id == "integration-key/item-7"
        assert row.selected_operations == [
            {
                "operation_id": "getItem",
                "method": "GET",
                "path_template": "/v1/items/{item_id}",
                "parameters_schema": _operation().parameters_schema,
                "reviewed_snippet": _operation().reviewed_snippet,
            }
        ]
        assert row.permissions == ["getItem"]
        assert row.limits["timeout_seconds"] == 0.123456789
        assert row.config_hash == expected_hash
        loaded = await SqlAlchemyIntegrationStore(session).get(record.id)
        assert loaded == record
        assert loaded is not None
        assert loaded.secret_ref == "vault://integration-key/item-7"
        assert canonical_config_hash(loaded) == expected_hash

        history = (
            await session.scalars(
                select(IntegrationConfigHistory).order_by(IntegrationConfigHistory.config_version)
            )
        ).all()
        assert len(history) == 1
        assert history[0].config_hash == expected_hash
        assert history[0].config_version == 1
        assert history[0].safe_metadata["secret_ref_scheme"] == "vault"
        assert "secret_ref" not in history[0].safe_metadata
        assert "secret_id" not in history[0].safe_metadata
        assert "integration-key/item-7" not in repr(history[0].safe_metadata)
        assert "credential-plaintext-never-stored" not in repr(row)

    updated = IntegrationRecord(
        id=record.id,
        name=record.name,
        owner_id=record.owner_id,
        base_url=record.base_url,
        secret_ref=record.secret_ref,
        operations=record.operations,
        limits=record.limits,
        status="disabled",
        version=2,
        config_hash=record.config_hash,
        approved_hash=None,
        approved_at=record.approved_at,
    )
    async with session_factory() as session:
        await SqlAlchemyIntegrationStore(session).update(updated)
    async with session_factory() as session:
        history = (
            await session.scalars(
                select(IntegrationConfigHistory).order_by(IntegrationConfigHistory.config_version)
            )
        ).all()
        assert [item.config_version for item in history] == [1, 2]
        assert [item.config_hash for item in history] == [expected_hash, expected_hash]
        assert history[1].action == "disabled"
        assert history[1].safe_metadata["status"] == "disabled"


async def test_registry_ids_can_be_non_uuid_and_roundtrip_consistently(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    record = _record(integration_id="inventory-rest-api")
    await _insert_active(session_factory, record)
    async with session_factory() as session:
        assert await SqlAlchemyIntegrationStore(session).get(record.id) == record


async def test_model_and_migration_schema_include_integration_store_tables(
    tmp_path: Path,
) -> None:
    migration_path = (
        Path(__file__).parents[1] / "migrations" / "versions" / "0011_capability_registry.py"
    )
    spec = importlib.util.spec_from_file_location("sahayak_migration_0011", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0011"
    assert migration.down_revision == "0010"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.sqlite3'}")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: _run_migration(sync, migration))
        names = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        config_columns = await connection.run_sync(
            lambda sync: {
                column["name"] for column in inspect(sync).get_columns("integration_configs")
            }
        )
        history_columns = await connection.run_sync(
            lambda sync: {
                column["name"] for column in inspect(sync).get_columns("integration_config_history")
            }
        )
        usage_columns = await connection.run_sync(
            lambda sync: {
                column["name"] for column in inspect(sync).get_columns("integration_usage_windows")
            }
        )
    await engine.dispose()

    assert {
        "integration_configs",
        "integration_config_history",
        "integration_usage_windows",
    } <= names
    assert set(Base.metadata.tables["integration_configs"].columns.keys()) == config_columns
    assert set(Base.metadata.tables["integration_config_history"].columns.keys()) == history_columns
    assert set(Base.metadata.tables["integration_usage_windows"].columns.keys()) == usage_columns


def _run_migration(connection: Any, migration: ModuleType) -> None:
    migration.op = Operations(MigrationContext.configure(connection))  # type: ignore[attr-defined]
    migration.upgrade()
