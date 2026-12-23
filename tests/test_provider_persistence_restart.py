"""Durable provider lifecycle checks with isolated SQLite databases."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.capability_admin import decide_capability_approval, propose_provider_activation
from core.db.base import Base
from core.db.models import ChannelIdentity, ProviderConfigHistory, Secret, User
from core.db.models import ProviderConfig as ProviderConfigRow
from core.models.provider_registry import (
    EndpointResolution,
    PricingMetadata,
    ProbeMessage,
    ProviderConfig,
    ProviderConfigProtocol,
    ProviderRegistry,
    canonical_config_hash,
)
from core.models.provider_repository import ProviderRepository
from core.security.crypto import SecretVault

OWNER_ID = uuid.UUID("bedc87db-4bd1-4568-a86b-8fe36842a1fc")
OWNER_TELEGRAM_ID = "54321"
SECRET_ID = "provider-key-ref"
SYNTHETIC_CREDENTIAL = "synthetic-test-only-value"
TEST_MASTER_KEY = bytes(32)


def _provider(
    name: str = "Restart test provider",
    secret_ref: str | None = "vault://provider-key-ref",
) -> ProviderConfig:
    return ProviderConfig(
        id=str(uuid.uuid4()),
        name=name,
        provider_type="llm",
        base_url="https://provider.example.com/v1",
        model_id="synthetic/model",
        auth_method="secret_ref" if secret_ref else "none",
        secret_id=secret_ref,
        capabilities=("chat",),
        context_window=4096,
        max_output_tokens=512,
        timeout_seconds=4.25,
        concurrency_limit=2,
        pricing=PricingMetadata(
            input_per_million_usd=0.01,
            output_per_million_usd=0.02,
            reviewed_by="synthetic-test",
            reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


async def _create_database(
    url: str,
) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _synthetic_probe(
    provider: ProviderConfigProtocol, messages: tuple[ProbeMessage, ...]
) -> bool:
    assert provider.model_id == "synthetic/model"
    assert messages and "provider-check-ok" in messages[0].content
    return True


def _registry(session: AsyncSession, pricing: PricingMetadata) -> ProviderRegistry:
    return ProviderRegistry(
        ProviderRepository(session, OWNER_ID),
        _synthetic_probe,
        approved_pricing={("llm", "synthetic/model"): pricing},
        endpoint_validator=lambda _host: EndpointResolution(
            dnssec_validated=True,
            addresses=("8.8.8.8",),
        ),
    )


async def _insert_owner(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        session.add_all(
            [
                User(id=OWNER_ID, display_name="Test owner", role="owner"),
                ChannelIdentity(
                    user_id=OWNER_ID,
                    channel="telegram",
                    channel_user_id=OWNER_TELEGRAM_ID,
                    allowed=True,
                ),
            ]
        )
        await session.commit()


async def _insert_synthetic_secret(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        vault = SecretVault(session, TEST_MASTER_KEY)
        await vault.store(
            SECRET_ID,
            OWNER_ID,
            "Synthetic provider test key",
            SYNTHETIC_CREDENTIAL,
            "llm_provider",
        )
        await session.commit()


async def test_approved_active_provider_survives_restart_and_is_selectable(
    tmp_path,
) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'provider-restart.sqlite3'}"
    first_engine, first_factory = await _create_database(database_url)
    provider = _provider()
    await _insert_owner(first_factory)
    await _insert_synthetic_secret(first_factory)
    deps = type(
        "ApprovalDeps",
        (),
        {
            "settings": type("Settings", (), {"owner_telegram_id": OWNER_TELEGRAM_ID})(),
            "session_factory": first_factory,
        },
    )()

    async with first_factory() as session:
        registry = _registry(session, provider.pricing)
        registered = await registry.register(provider)
        validated = await registry.validate(registered.id)
        assert validated.status == "validated"
        approval = await propose_provider_activation(deps, OWNER_TELEGRAM_ID, provider.id, registry)
        active = await decide_capability_approval(
            deps,
            OWNER_TELEGRAM_ID,
            approval.id,
            "approve",
            provider_registry=registry,
        )
        assert isinstance(active, ProviderConfig)
        assert active.status == "active"
        await session.commit()

    await first_engine.dispose()

    reopened_engine, reopened_factory = await _create_database(database_url)
    try:
        async with reopened_factory() as session:
            repository = ProviderRepository(session, OWNER_ID)
            active_records = [
                row
                for row in await repository.list()
                if row.provider_type == "llm"
                and row.status == "active"
                and row.validated_at is not None
            ]
            assert [row.id for row in active_records] == [provider.id]
            restored = active_records[0]
            assert restored.version == active.version
            assert restored.config_hash == canonical_config_hash(provider)
            assert canonical_config_hash(restored) == canonical_config_hash(provider)
            assert restored.timeout_seconds == 4.25
            assert restored.secret_id == "vault://provider-key-ref"

            history = list(
                (
                    await session.scalars(
                        select(ProviderConfigHistory)
                        .where(ProviderConfigHistory.provider_config_id == uuid.UUID(provider.id))
                        .order_by(ProviderConfigHistory.config_version)
                    )
                ).all()
            )
            assert [(row.action, row.config_version) for row in history] == [
                ("registered", 1),
                ("updated", 2),
                ("updated", 3),
                ("updated", 4),
            ]
            assert all("secret_id" not in row.safe_metadata for row in history)
            assert all(SECRET_ID not in repr(row.safe_metadata) for row in history)
            assert all(SYNTHETIC_CREDENTIAL not in repr(row.safe_metadata) for row in history)

            row = await session.get(ProviderConfigRow, uuid.UUID(provider.id))
            assert row is not None
            assert row.lifecycle_state == "active"
            assert row.auth_method == "secret_ref"
            assert row.secret_id == SECRET_ID
            secret = await session.get(Secret, SECRET_ID)
            assert secret is not None
            assert SYNTHETIC_CREDENTIAL.encode() not in secret.ciphertext
            assert (
                await SecretVault(session, TEST_MASTER_KEY).resolve(
                    SECRET_ID, OWNER_ID, "llm_provider"
                )
                == SYNTHETIC_CREDENTIAL
            )
    finally:
        await reopened_engine.dispose()


async def test_repository_transaction_rollback_restores_persisted_active_state(tmp_path) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'provider-rollback.sqlite3'}"
    engine, factory = await _create_database(database_url)
    provider = _provider(secret_ref=None)
    await _insert_owner(factory)
    try:
        async with factory() as session:
            repository = ProviderRepository(session, OWNER_ID)
            async with repository.transaction():
                await repository.add(provider)
            active = replace(
                provider,
                status="active",
                version=2,
                validated_at=datetime(2026, 1, 2, tzinfo=UTC),
            )
            async with repository.transaction():
                await repository.update(active, expected_version=1)

            with pytest.raises(RuntimeError, match="abort test transaction"):
                async with repository.transaction():
                    await repository.update(
                        replace(active, status="disabled", version=3), expected_version=2
                    )
                    raise RuntimeError("abort test transaction")

        async with factory() as session:
            repository = ProviderRepository(session, OWNER_ID)
            persisted = await repository.get(provider.id)
            assert persisted is not None
            assert persisted.status == "active"
            assert persisted.version == 2
            history = list(
                (
                    await session.scalars(
                        select(ProviderConfigHistory).order_by(ProviderConfigHistory.config_version)
                    )
                ).all()
            )
            assert [(row.action, row.config_version) for row in history] == [
                ("registered", 1),
                ("updated", 2),
            ]
            row = await session.get(ProviderConfigRow, uuid.UUID(provider.id))
            assert row is not None and row.lifecycle_state == "active"
    finally:
        await engine.dispose()
