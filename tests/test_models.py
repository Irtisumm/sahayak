"""Schema tests: required tables register, and create_all works on SQLite (LITE MODE)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from core.db import models  # noqa: F401  (registers tables on Base.metadata)
from core.db.base import Base

_EXPECTED_TABLES = {
    "users",
    "channel_identities",
    "events",
    "conversations",
    "messages",
    "tasks",
    "task_steps",
    "tool_calls",
    "approvals",
    "memories",
    "skills",
    "skill_versions",
    "skill_runs",
    "demonstrations",
    "demo_events",
    "reflections",
    "improvement_proposals",
    "schedules",
    "secrets",
    "outbox",
    "settings",
    "audit_logs",
    "user_prefs",
    "memory_chunks",
    "procedural_skills",
    "forgotten_facts",
    "memory_facts",
    "memory_episodes",
    "memory_embeddings",
    "provider_configs",
    "provider_config_history",
    "integration_configs",
    "integration_config_history",
    "integration_usage_windows",
}


def test_metadata_has_required_tables() -> None:
    assert len(Base.metadata.tables) == len(_EXPECTED_TABLES)
    assert _EXPECTED_TABLES == set(Base.metadata.tables)


async def test_create_all_on_sqlite() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with engine.connect() as conn:
        result = await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        tables = {row[0] for row in result.fetchall()}

    await engine.dispose()
    assert _EXPECTED_TABLES <= tables
