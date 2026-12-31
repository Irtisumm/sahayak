"""Provider pricing schema migration and historical round-trip coverage."""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Float, Integer, Text, create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.db.base import Base
from core.db.models import ProviderConfig, ProviderConfigHistory, User
from core.models.provider_registry import PricingMetadata
from core.models.provider_registry import ProviderConfig as ProviderConfigValue
from core.models.provider_repository import ProviderRepository

_OWNER_ID = uuid.UUID("b905e843-f4ad-4162-9b13-9bd3daf77a31")
_PROVIDER_ID = "b905e843-f4ad-4162-9b13-9bd3daf77a32"


def _load_migration() -> Any:
    path = (
        Path(__file__).resolve().parents[1] / "migrations/versions/0013_provider_pricing_terms.py"
    )
    spec = importlib.util.spec_from_file_location("sahayak_migration_0013", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _apply(migration: Any, connection: Any, *, downgrade: bool = False) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        (migration.downgrade if downgrade else migration.upgrade)()


def test_pricing_migration_is_additive_and_reversible() -> None:
    migration = _load_migration()
    assert migration.revision == "0013"
    assert migration.down_revision == "0012"
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE provider_configs ("
                "id TEXT PRIMARY KEY, "
                "price_input_per_million FLOAT, "
                "price_output_per_million FLOAT)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE provider_config_history ("
                "id TEXT PRIMARY KEY, provider_config_id TEXT NOT NULL, "
                "FOREIGN KEY(provider_config_id) REFERENCES provider_configs(id))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO provider_configs "
                "(id, price_input_per_million, price_output_per_million) "
                "VALUES ('existing', 0.15, 0.60), ('legacy-null', NULL, NULL)"
            )
        )
        connection.execute(
            text("INSERT INTO provider_config_history VALUES ('history', 'existing')")
        )
        before = {item["name"] for item in inspect(connection).get_columns("provider_configs")}
        _apply(migration, connection)
        columns = {
            item["name"]: item for item in inspect(connection).get_columns("provider_configs")
        }
        assert set(columns) - before == {
            "pricing_model",
            "fixed_cost_usd",
            "included_input_tokens",
            "included_output_tokens",
        }
        assert isinstance(columns["pricing_model"]["type"], Text)
        assert columns["pricing_model"]["nullable"] is False
        assert isinstance(columns["fixed_cost_usd"]["type"], Float)
        assert columns["fixed_cost_usd"]["nullable"] is True
        assert isinstance(columns["included_input_tokens"]["type"], Integer)
        assert isinstance(columns["included_output_tokens"]["type"], Integer)
        constraints = {
            item["name"] for item in inspect(connection).get_check_constraints("provider_configs")
        }
        assert constraints == {
            "ck_provider_configs_pricing_model",
            "ck_provider_configs_pricing_terms",
        }
        rows = connection.execute(
            text("SELECT id, pricing_model, fixed_cost_usd FROM provider_configs ORDER BY id")
        ).all()
        assert rows == [("existing", "token", None), ("legacy-null", "token", None)]
        for invalid_values in (
            "'missing-subscription-terms', 'fixed_subscription', NULL, NULL, NULL, 0, 1",
        ):
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(
                        text(
                            "INSERT INTO provider_configs "
                            "(id, pricing_model, price_input_per_million, "
                            "price_output_per_million, fixed_cost_usd, included_input_tokens, "
                            "included_output_tokens) VALUES (" + invalid_values + ")"
                        )
                    )
        connection.execute(
            text("INSERT INTO provider_config_history VALUES ('later-history', 'existing')")
        )
        _apply(migration, connection, downgrade=True)
        assert {
            item["name"] for item in inspect(connection).get_columns("provider_configs")
        } == before
        assert connection.scalar(text("SELECT COUNT(*) FROM provider_configs")) == 2
        assert connection.scalar(text("SELECT COUNT(*) FROM provider_config_history")) == 2
    engine.dispose()


async def test_fixed_subscription_terms_round_trip_through_provider_history() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    pricing = PricingMetadata(
        input_per_million_usd=None,
        output_per_million_usd=None,
        reviewed_by="owner-review",
        reviewed_at=datetime(2026, 12, 24, 12, 30, tzinfo=UTC),
        approved=True,
        accounting_model="fixed_subscription",
        fixed_cost_usd=7.25,
        included_input_tokens=125_000,
        included_output_tokens=12_500,
    )
    provider = ProviderConfigValue(
        id=_PROVIDER_ID,
        name="Fixed Subscription",
        provider_type="llm",
        base_url="https://provider.example.com/v1",
        model_id="subscription-model",
        auth_method="none",
        secret_id=None,
        capabilities=("chat", "tools"),
        context_window=128_000,
        max_output_tokens=12_500,
        timeout_seconds=25.0,
        concurrency_limit=3,
        pricing=pricing,
    )
    try:
        async with factory() as session:
            session.add(User(id=_OWNER_ID, display_name="Owner", role="owner"))
            await session.flush()
            repository = ProviderRepository(session, _OWNER_ID)
            await repository.add(provider)
            row = await session.get(ProviderConfig, uuid.UUID(_PROVIDER_ID))
            assert row is not None
            assert row.pricing_model == "fixed_subscription"
            assert row.price_input_per_million is None
            assert row.price_output_per_million is None
            assert row.fixed_cost_usd == 7.25
            assert row.included_input_tokens == 125_000
            assert row.included_output_tokens == 12_500
            history_row = await session.scalar(
                select(ProviderConfigHistory).where(
                    ProviderConfigHistory.provider_config_id == uuid.UUID(_PROVIDER_ID)
                )
            )
            assert history_row is not None
            assert history_row.safe_metadata["pricing"] == {
                "pricing_model": "fixed_subscription",
                "accounting_model": "fixed_subscription",
                "input_per_million_usd": None,
                "output_per_million_usd": None,
                "fixed_cost_usd": 7.25,
                "included_input_tokens": 125_000,
                "included_output_tokens": 12_500,
                "reviewed_by": "owner-review",
                "reviewed_at": "2026-12-24T12:30:00+00:00",
                "approved": True,
            }
            restored = await repository.get(provider.id)
            assert restored is not None
            assert restored.pricing == pricing
    finally:
        await engine.dispose()
