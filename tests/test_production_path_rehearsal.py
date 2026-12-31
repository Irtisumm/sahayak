"""Disposable SQLite production-path schema, backup, and restore rehearsal."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.run_lite import _ensure_lite_schema
from core.api_budget import PRICES, RequestBudget
from core.db.base import Base
from core.db.models import (
    Conversation,
    Memory,
    Message,
    ProviderConfig,
    ProviderConfigHistory,
    Setting,
    Skill,
    SkillVersion,
    Task,
    User,
)

_OWNER_ID = uuid.UUID("6a90d6cb-50fc-4bd8-b0c5-a4c2eec45f80")
_PROVIDER_ID = uuid.UUID("6a90d6cb-50fc-4bd8-b0c5-a4c2eec45f81")
_CONVERSATION_ID = uuid.UUID("6a90d6cb-50fc-4bd8-b0c5-a4c2eec45f82")
_MEMORY_ID = uuid.UUID("6a90d6cb-50fc-4bd8-b0c5-a4c2eec45f83")
_TASK_ID = "tsk_rehearsal_001"
_MODEL_ID = "gpt-4o-mini"
_PROVIDER_SELECTION: dict[str, Any] = {
    "provider_id": str(_PROVIDER_ID),
    "version": 4,
    "config_hash": "rehearsal-config-hash",
    "model_id": _MODEL_ID,
    "base_url": "https://provider.example.invalid/v1",
    "auth_ref": "vault://synthetic-provider-key",
    "pricing": {"input_per_million_usd": 0.15, "output_per_million_usd": 0.6},
    "context_window": 8192,
    "max_output_tokens": 512,
    "capabilities": ["chat"],
}


def _load_migration_0012() -> Any:
    import importlib.util

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0012_task_provider_selection.py"
    )
    spec = importlib.util.spec_from_file_location("sahayak_migration_0012", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _new_budget(path: Path, *, auth_id: str | None = None) -> RequestBudget:
    return RequestBudget(
        max_requests=5,
        max_input_tokens=10_000,
        max_output_tokens=2_000,
        max_cost_usd=1.0,
        deadline_seconds=86_400,
        prices={_MODEL_ID: PRICES[_MODEL_ID]},
        state_path=path,
        expected_auth_id=auth_id,
        rolling_window_seconds=86_400,
    )


def _sqlite_backup(source: Path, destination: Path) -> None:
    """Take a consistent online backup from one disposable SQLite file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as source_db, sqlite3.connect(destination) as target_db:
        source_db.execute("PRAGMA query_only = ON")
        source_db.backup(target_db)
        assert target_db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def _integrity(path: Path) -> str:
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as connection:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])


async def _populate(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        session.add(User(id=_OWNER_ID, display_name="Rehearsal owner", role="owner"))
        await session.flush()
        session.add_all(
            [
                Conversation(
                    id=_CONVERSATION_ID,
                    user_id=_OWNER_ID,
                    channel="web",
                    chat_id="synthetic-chat",
                    title="Backup rehearsal conversation",
                ),
                Memory(
                    id=_MEMORY_ID,
                    user_id=_OWNER_ID,
                    type="fact",
                    content="Synthetic fact that must survive the rehearsal.",
                    importance=0.9,
                    source="migration-rehearsal",
                ),
                Skill(
                    id="rehearsal-skill",
                    description="Synthetic durable skill for restore verification.",
                    active_version=1,
                    enabled=True,
                    origin="manual",
                ),
                Task(
                    id=_TASK_ID,
                    user_id=_OWNER_ID,
                    goal="Preserve a synthetic in-flight task.",
                    status="running",
                    plan={"steps": ["migrate", "backup", "restore"]},
                    result=None,
                    error=None,
                    token_usage={"requests": 1},
                    provider_selection=_PROVIDER_SELECTION,
                ),
                ProviderConfig(
                    id=_PROVIDER_ID,
                    name="rehearsal-provider",
                    display_name="Rehearsal provider",
                    provider="openai-compatible",
                    provider_type="llm",
                    base_url=_PROVIDER_SELECTION["base_url"],
                    model=_MODEL_ID,
                    auth_method="secret_ref",
                    secret_id="synthetic-provider-key",
                    capabilities=["chat"],
                    context_window_tokens=8192,
                    max_output_tokens=512,
                    timeout_seconds=12.5,
                    max_concurrency=2,
                    price_input_per_million=0.15,
                    price_output_per_million=0.6,
                    price_currency="USD",
                    price_verified=True,
                    lifecycle_state="active",
                    config_hash=_PROVIDER_SELECTION["config_hash"],
                    config_version=4,
                    validation_status="valid",
                    health_status="healthy",
                    owner_id=_OWNER_ID,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Message(
                    conversation_id=_CONVERSATION_ID,
                    direction="in",
                    role="user",
                    text="Synthetic backup fixture.",
                    content={"text": "Synthetic backup fixture."},
                ),
                SkillVersion(
                    skill_id="rehearsal-skill",
                    version=1,
                    git_commit="synthetic-commit",
                    manifest={"name": "rehearsal-skill"},
                    test_report={"passed": True},
                ),
                ProviderConfigHistory(
                    id=uuid.uuid4(),
                    provider_config_id=_PROVIDER_ID,
                    safe_metadata={
                        "model_id": _MODEL_ID,
                        "config_version": 4,
                        "pricing": _PROVIDER_SELECTION["pricing"],
                    },
                    action="activated",
                    config_hash=_PROVIDER_SELECTION["config_hash"],
                    config_version=4,
                ),
                Setting(
                    key=f"owner:{_OWNER_ID}:llm.active_provider",
                    value=str(_PROVIDER_ID),
                ),
            ]
        )
        await session.commit()


async def _assert_persisted_state(
    database: Path,
    budget_ledger: Path,
    expected_ledger: bytes,
    expected_marker: bytes,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            owner = await session.get(User, _OWNER_ID)
            conversation = await session.get(Conversation, _CONVERSATION_ID)
            memory = await session.get(Memory, _MEMORY_ID)
            skill = await session.get(Skill, "rehearsal-skill")
            task = await session.get(Task, _TASK_ID)
            provider = await session.get(ProviderConfig, _PROVIDER_ID)
            assert owner is not None and owner.display_name == "Rehearsal owner"
            assert conversation is not None and conversation.chat_id == "synthetic-chat"
            assert memory is not None and memory.content.startswith("Synthetic fact")
            assert skill is not None and skill.active_version == 1
            assert task is not None and task.status == "running"
            assert task.provider_selection == _PROVIDER_SELECTION
            assert provider is not None and provider.lifecycle_state == "active"
            assert provider.config_version == 4
            message = await session.scalar(
                select(Message).where(Message.conversation_id == _CONVERSATION_ID)
            )
            assert message is not None and message.text == "Synthetic backup fixture."
            version = await session.get(SkillVersion, ("rehearsal-skill", 1))
            assert version is not None and version.manifest == {"name": "rehearsal-skill"}
            selected = await session.get(Setting, f"owner:{_OWNER_ID}:llm.active_provider")
            assert selected is not None and selected.value == str(_PROVIDER_ID)
    finally:
        await engine.dispose()

    assert budget_ledger.read_bytes() == expected_ledger  # noqa: ASYNC240
    assert budget_ledger.with_suffix(".auth.json").read_bytes() == expected_marker
    restored_budget = _new_budget(budget_ledger, auth_id=json.loads(expected_ledger)["auth_id"])
    restored_budget.verify_ledger()
    assert restored_budget.used_requests == 1


async def _rehearse(tmp_path: Path) -> None:
    source_root = tmp_path / "source-state"
    source_root.mkdir()
    source_db = source_root / "sahayak.db"
    source_ledger = source_root / "state" / "llm_budget_state.json"
    engine = create_async_engine(f"sqlite+aiosqlite:///{source_db}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await _populate(factory)
    await engine.dispose()

    # Simulate the prior schema. Apply 0012 to this disposable database and then
    # run the real additive/idempotent LITE MODE startup path twice.
    with create_engine(f"sqlite:///{source_db}").begin() as connection:
        connection.execute(text("ALTER TABLE tasks DROP COLUMN provider_selection"))
        migration = _load_migration_0012()
        assert migration.revision == "0012" and migration.down_revision == "0011"
        _apply_migration(migration, connection)
        connection.execute(
            text("UPDATE tasks SET provider_selection = :selection WHERE id = :task_id"),
            {"selection": json.dumps(_PROVIDER_SELECTION), "task_id": _TASK_ID},
        )
    engine = create_async_engine(f"sqlite+aiosqlite:///{source_db}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await _ensure_lite_schema(factory)
    await _ensure_lite_schema(factory)
    await engine.dispose()

    budget = _new_budget(source_ledger)
    budget.reserve(_MODEL_ID, est_input_tokens=37, max_output_tokens=41)
    budget.verify_ledger()
    expected_ledger = source_ledger.read_bytes()
    expected_marker = source_ledger.with_suffix(".auth.json").read_bytes()

    backup_db = tmp_path / "backup" / "sahayak.db"
    _sqlite_backup(source_db, backup_db)
    backup_ledger = backup_db.parent / "state" / source_ledger.name
    backup_ledger.parent.mkdir(parents=True)
    backup_ledger.write_bytes(expected_ledger)
    backup_marker = backup_ledger.with_suffix(".auth.json")
    backup_marker.write_bytes(expected_marker)

    restore_db = tmp_path / "restore" / "sahayak.db"
    _sqlite_backup(backup_db, restore_db)
    restore_ledger = restore_db.parent / "state" / source_ledger.name
    restore_ledger.parent.mkdir(parents=True)
    restore_ledger.write_bytes(backup_ledger.read_bytes())
    restore_ledger.with_suffix(".auth.json").write_bytes(backup_marker.read_bytes())

    assert _integrity(source_db) == _integrity(backup_db) == _integrity(restore_db) == "ok"
    await _assert_persisted_state(restore_db, restore_ledger, expected_ledger, expected_marker)


def _apply_migration(migration: Any, connection: Any, *, downgrade: bool = False) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        (migration.downgrade if downgrade else migration.upgrade)()


def test_migration_0012_is_additive_and_reversible_on_sqlite() -> None:
    migration = _load_migration_0012()
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        Base.metadata.create_all(connection)
        connection.execute(text("ALTER TABLE tasks DROP COLUMN provider_selection"))
        connection.execute(
            text(
                "INSERT INTO tasks (id, goal, status, plan, result, error, token_usage) "
                "VALUES ('task-migration', 'preserve me', 'running', '{}', 'null', 'null', '{}')"
            )
        )
        _apply_migration(migration, connection)
        assert "provider_selection" in {
            item["name"] for item in inspect(connection).get_columns("tasks")
        }
        _apply_migration(migration, connection, downgrade=True)
        assert "provider_selection" not in {
            item["name"] for item in inspect(connection).get_columns("tasks")
        }
        assert (
            connection.scalar(text("SELECT goal FROM tasks WHERE id = 'task-migration'"))
            == "preserve me"
        )
    engine.dispose()


def test_sqlite_production_path_migrate_backup_restore_preserves_durable_state(
    tmp_path: Path,
) -> None:
    """Rehearse disposable DB migration, backup, restore, and budget preservation."""
    asyncio.run(_rehearse(tmp_path))


async def test_lite_provider_pricing_drift_adds_columns_preserving_legacy_rows(
    tmp_path: Path,
) -> None:
    """LITE startup adds missing pricing fields without rewriting provider data."""
    database = tmp_path / "legacy-lite.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "CREATE TABLE provider_configs ("
                    "id TEXT PRIMARY KEY, price_input_per_million FLOAT, "
                    "price_output_per_million FLOAT)"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO provider_configs VALUES "
                    "('priced', 0.15, 0.60), ('legacy-null', NULL, NULL)"
                )
            )

        await _ensure_lite_schema(factory)
        await _ensure_lite_schema(factory)
        async with engine.connect() as connection:
            columns = await connection.run_sync(
                lambda sync: {
                    column["name"] for column in inspect(sync).get_columns("provider_configs")
                }
            )
            assert {
                "pricing_model",
                "fixed_cost_usd",
                "included_input_tokens",
                "included_output_tokens",
            } <= columns
            rows = (
                await connection.execute(
                    text(
                        "SELECT id, pricing_model, price_input_per_million, "
                        "price_output_per_million FROM provider_configs ORDER BY id"
                    )
                )
            ).all()
            assert rows == [
                ("legacy-null", "token", None, None),
                ("priced", "token", 0.15, 0.60),
            ]
    finally:
        await engine.dispose()
