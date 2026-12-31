"""Schema and migration coverage for durable capability registry metadata."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import CheckConstraint, Float, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from core.db import models  # noqa: F401
from core.db.base import Base
from core.db.models import IntegrationConfig, User, reserve_integration_usage

_REGISTRY_TABLES = {
    "provider_configs",
    "provider_config_history",
    "integration_configs",
    "integration_config_history",
    "integration_usage_windows",
}


def _load_migration() -> Any:
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0011_capability_registry.py"
    )
    spec = importlib.util.spec_from_file_location("sahayak_migration_0011", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migration = _load_migration()


def test_registry_tables_and_contract_columns_are_registered() -> None:
    assert _REGISTRY_TABLES <= set(Base.metadata.tables)
    providers = Base.metadata.tables["provider_configs"]
    integrations = Base.metadata.tables["integration_configs"]
    assert isinstance(providers.c.timeout_seconds.type, Float)
    provider_history = Base.metadata.tables["provider_config_history"]
    integration_history = Base.metadata.tables["integration_config_history"]

    assert {
        "name",
        "display_name",
        "provider_type",
        "base_url",
        "model",
        "auth_method",
        "secret_id",
        "capabilities",
        "context_window_tokens",
        "max_output_tokens",
        "timeout_seconds",
        "max_concurrency",
        "price_input_per_million",
        "price_output_per_million",
        "pricing_model",
        "fixed_cost_usd",
        "included_input_tokens",
        "included_output_tokens",
        "price_verified",
        "price_reviewed_at",
        "lifecycle_state",
        "fallback_order",
        "config_hash",
        "config_version",
        "validation_status",
        "validated_at",
        "validation_result",
        "health_status",
        "health_checked_at",
        "owner_id",
        "created_at",
        "updated_at",
    } <= set(providers.columns.keys())
    assert {
        "name",
        "display_name",
        "integration_type",
        "provider",
        "provider_config_id",
        "base_url",
        "auth_method",
        "secret_id",
        "capabilities",
        "selected_operations",
        "permissions",
        "limits",
        "approval_required",
        "timeout_seconds",
        "max_concurrency",
        "lifecycle_state",
        "fallback_order",
        "config_hash",
        "config_version",
        "validation_status",
        "validated_at",
        "validation_result",
        "health_status",
        "health_checked_at",
        "owner_id",
        "created_at",
        "updated_at",
    } <= set(integrations.columns.keys())
    for history in (provider_history, integration_history):
        assert {
            "safe_metadata",
            "action",
            "actor_id",
            "approval_id",
            "config_hash",
            "config_version",
            "created_at",
        } <= set(history.columns.keys())
        assert "secret_value" not in history.columns
        assert "credential_value" not in history.columns

    expected_provider_states = {
        "registered",
        "pending_validation",
        "validated",
        "active",
        "fallback",
        "disabled",
        "unhealthy",
        "revoked",
    }
    provider_checks = {
        str(item.sqltext) for item in providers.constraints if isinstance(item, CheckConstraint)
    }
    integration_checks = {
        str(item.sqltext) for item in integrations.constraints if isinstance(item, CheckConstraint)
    }
    assert any("'custom'" in check for check in provider_checks)
    assert any("'secret_ref'" in check for check in provider_checks)
    provider_lifecycle_check = next(
        check for check in provider_checks if "lifecycle_state IN" in check
    )
    assert all(f"'{state}'" in provider_lifecycle_check for state in expected_provider_states)
    assert any("'secret_ref'" in check for check in integration_checks)
    integration_lifecycle_check = next(
        check for check in integration_checks if "lifecycle_state IN" in check
    )
    assert all(
        f"'{state}'" in integration_lifecycle_check
        for state in {"inactive", "active", "disabled", "revoked"}
    )

    for table in (providers, integrations):
        assert any(
            constraint.__class__.__name__ == "UniqueConstraint" for constraint in table.constraints
        )
        assert any(isinstance(constraint, CheckConstraint) for constraint in table.constraints)
        assert any(
            index.name is not None and index.name.endswith("status_owner")
            for index in table.indexes
        )
        secret_fk = next(fk for fk in table.foreign_keys if fk.parent.name == "secret_id")
        assert secret_fk.target_fullname == "secrets.id"
    assert migration.revision == "0011"
    assert migration.down_revision == "0010"


async def test_integration_usage_window_reserves_atomically_and_checks_active_hash() -> None:
    from sqlalchemy import update

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    owner_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    integration_id = uuid.UUID("00000000-0000-0000-0000-000000000020")
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(id=owner_id, display_name="Owner", role="owner"))
        await session.flush()
        session.add(
            IntegrationConfig(
                id=integration_id,
                name="inventory",
                display_name="Inventory",
                integration_type="api",
                base_url="https://inventory.example.com",
                auth_method="none",
                capabilities=[],
                selected_operations=[],
                permissions=[],
                limits={},
                approval_required=True,
                timeout_seconds=5,
                max_concurrency=1,
                lifecycle_state="active",
                approved_hash="approved-hash",
                config_hash="approved-hash",
                config_version=1,
                validation_status="valid",
                health_status="healthy",
                owner_id=owner_id,
            )
        )
        await session.commit()

    async def reserve() -> bool:
        async with factory() as session:
            async with session.begin():
                return await reserve_integration_usage(
                    session,
                    integration_id=integration_id,
                    owner_id=owner_id,
                    expected_config_hash="approved-hash",
                    max_requests=1,
                    window_seconds=60,
                    now=now,
                )

    results = await asyncio.gather(reserve(), reserve())
    assert sorted(results) == [False, True]

    async with factory() as session:
        async with session.begin():
            changed = await session.execute(
                update(IntegrationConfig)
                .where(IntegrationConfig.id == integration_id)
                .values(lifecycle_state="disabled")
                .returning(IntegrationConfig.id)
            )
            assert changed.scalar_one_or_none() == integration_id
    async with factory() as session:
        async with session.begin():
            assert not await reserve_integration_usage(
                session,
                integration_id=integration_id,
                owner_id=owner_id,
                expected_config_hash="approved-hash",
                max_requests=1,
                window_seconds=60,
                now=now,
            )
    await engine.dispose()


async def test_create_all_adds_registry_tables_on_temporary_sqlite() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        names = await connection.run_sync(
            lambda sync_connection: set(inspect(sync_connection).get_table_names())
        )
    await engine.dispose()
    assert _REGISTRY_TABLES <= names


async def test_sqlite_enforces_registry_checks_and_name_uniqueness() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            text(
                "INSERT INTO users (id, display_name, role) VALUES "
                "('00000000-0000-0000-0000-000000000001', 'Owner', 'owner')"
            )
        )
        await connection.execute(
            text(
                "INSERT INTO provider_configs "
                "(id, name, display_name, provider, provider_type, auth_method, capabilities, "
                "context_window_tokens, max_output_tokens, timeout_seconds, max_concurrency, "
                "price_currency, price_verified, lifecycle_state, config_hash, config_version, "
                "validation_status, health_status, owner_id) VALUES "
                "('00000000-0000-0000-0000-000000000010', 'local', 'Local', 'local', 'llm', "
                "'none', '[]', 4096, 512, 1.375, 1, 'USD', 0, 'registered', 'hash-a', 1, "
                "'unvalidated', 'unknown', '00000000-0000-0000-0000-000000000001')"
            )
        )
        persisted_timeout = await connection.scalar(
            text("SELECT timeout_seconds FROM provider_configs WHERE name = 'local'")
        )
        assert persisted_timeout == pytest.approx(1.375)
        invalid_bounds = text(
            "INSERT INTO provider_configs "
            "(id, name, display_name, provider, provider_type, auth_method, capabilities, "
            "context_window_tokens, max_output_tokens, timeout_seconds, max_concurrency, "
            "price_currency, price_verified, lifecycle_state, config_hash, config_version, "
            "validation_status, health_status, owner_id) VALUES "
            "('00000000-0000-0000-0000-000000000011', 'invalid', 'Invalid', 'local', 'llm', "
            "'none', '[]', 100, 200, 30, 1, 'USD', 0, 'registered', 'hash-b', 1, "
            "'unvalidated', 'unknown', '00000000-0000-0000-0000-000000000001')"
        )
        with pytest.raises(IntegrityError):
            async with connection.begin_nested():
                await connection.execute(invalid_bounds)
        duplicate_name = text(
            "INSERT INTO provider_configs "
            "(id, name, display_name, provider, provider_type, auth_method, capabilities, "
            "context_window_tokens, max_output_tokens, timeout_seconds, max_concurrency, "
            "price_currency, price_verified, lifecycle_state, config_hash, config_version, "
            "validation_status, health_status, owner_id) VALUES "
            "('00000000-0000-0000-0000-000000000012', 'local', 'Duplicate', 'local', 'llm', "
            "'none', '[]', 4096, 512, 30, 1, 'USD', 0, 'registered', 'hash-c', 1, "
            "'unvalidated', 'unknown', '00000000-0000-0000-0000-000000000001')"
        )
        with pytest.raises(IntegrityError):
            async with connection.begin_nested():
                await connection.execute(duplicate_name)
    await engine.dispose()


def test_migration_upgrade_and_downgrade_create_only_new_tables() -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE users (id CHAR(32) PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE secrets (id TEXT PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE approvals (id TEXT PRIMARY KEY)"))
        before = set(inspect(connection).get_table_names())
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
        upgraded = set(inspect(connection).get_table_names())
        assert upgraded - before == _REGISTRY_TABLES
        connection.execute(
            text("INSERT INTO users (id) VALUES ('00000000-0000-0000-0000-000000000001')")
        )
        connection.execute(
            text(
                "INSERT INTO provider_configs "
                "(id, name, display_name, provider, provider_type, auth_method, capabilities, "
                "context_window_tokens, max_output_tokens, timeout_seconds, max_concurrency, "
                "price_currency, price_verified, lifecycle_state, config_hash, config_version, "
                "validation_status, health_status, owner_id) VALUES "
                "('00000000-0000-0000-0000-000000000010', 'fractional', 'Fractional', 'test', "
                "'custom', 'none', '[]', 4096, 512, 0.375, 1, 'USD', 0, 'registered', "
                "'hash-fractional', 1, 'unvalidated', 'unknown', "
                "'00000000-0000-0000-0000-000000000001')"
            )
        )
        persisted_timeout = connection.scalar(
            text("SELECT timeout_seconds FROM provider_configs WHERE name = 'fractional'")
        )
        assert persisted_timeout == pytest.approx(0.375)
        with Operations.context(context):
            migration.downgrade()
        downgraded = set(inspect(connection).get_table_names())
    engine.dispose()
    assert downgraded == before
