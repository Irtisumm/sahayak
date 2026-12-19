"""Permanent SQLite preservation and read-only preflight tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio.engine import AsyncEngine

from apps.persistence_audit import PersistenceAuditError, audit_sqlite, require_startup_safe
from apps.run_lite import _ensure_lite_schema
from core.db import models as _models  # noqa: F401  # register every table
from core.db.base import Base
from core.db.session import build_engine

_PRIVATE_PAYLOAD = '{"type":"text","text":"private-row-must-not-be-exported"}'


async def _file_db(tmp_path: Path) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path]:
    path = tmp_path / "permanent.db"
    engine = build_engine(f"sqlite+aiosqlite:///{path}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, factory, path


async def _seed_outbox(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        connection = await session.connection()
        await connection.exec_driver_sql(
            "INSERT INTO outbox (channel, chat_id, payload, dedupe_key, status, attempts) "
            "VALUES ('telegram', 'owner', ?, 'preserved-row', 'pending', 0)",
            (_PRIVATE_PAYLOAD,),
        )
        await session.commit()


async def _table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        rows = (
            await connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ).fetchall()
    return {str(row[0]) for row in rows}


async def _outbox_payloads(factory: async_sessionmaker[AsyncSession]) -> list[Any]:
    async with factory() as session:
        connection = await session.connection()
        rows = (await connection.exec_driver_sql("SELECT payload FROM outbox")).fetchall()
    return [row[0] for row in rows]


async def test_legacy_outbox_fails_closed_without_deleting_any_rows(tmp_path: Path) -> None:
    engine, factory, _path = await _file_db(tmp_path)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("ALTER TABLE outbox DROP COLUMN locked_until")
    await _seed_outbox(factory)
    before_tables = await _table_names(engine)

    with pytest.raises(RuntimeError, match="unsafe legacy Lite schema"):
        await _ensure_lite_schema(factory)

    assert await _table_names(engine) == before_tables
    assert await _outbox_payloads(factory) == [_PRIVATE_PAYLOAD]
    await engine.dispose()


async def test_read_only_audit_reports_metadata_without_exporting_personal_rows(
    tmp_path: Path,
) -> None:
    engine, factory, path = await _file_db(tmp_path)
    await _seed_outbox(factory)
    await engine.dispose()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    report = audit_sqlite(path)

    assert report["startup_safe"] is True
    assert report["integrity_ok"] is True
    assert report["foreign_key_violations"] == 0
    assert report["missing_tables"] == []
    assert report["row_counts"]["outbox"] == 1
    assert _PRIVATE_PAYLOAD not in json.dumps(report)
    assert "private-row-must-not-be-exported" not in json.dumps(report)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    require_startup_safe(report)


async def test_audit_marks_legacy_outbox_unsafe_and_preserves_it(tmp_path: Path) -> None:
    engine, factory, path = await _file_db(tmp_path)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("ALTER TABLE outbox DROP COLUMN locked_until")
    await _seed_outbox(factory)
    await engine.dispose()
    before = path.read_bytes()

    report = audit_sqlite(path)

    assert report["unsafe_legacy_outbox"] is True
    assert report["startup_safe"] is False
    with pytest.raises(PersistenceAuditError, match="preflight is unsafe"):
        require_startup_safe(report)
    assert path.read_bytes() == before


@pytest.mark.parametrize("relative", ["sahayak.db", "data/sahayak.db"])
def test_audit_requires_an_explicit_absolute_existing_path(relative: str) -> None:
    with pytest.raises(PersistenceAuditError, match="absolute"):
        audit_sqlite(relative)


def test_audit_refuses_to_create_a_missing_database(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(PersistenceAuditError, match="existing"):
        audit_sqlite(missing)
    assert not missing.exists()
