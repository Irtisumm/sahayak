"""Unit tests for migration 0002's inspect-based PK-name reconciliation.

``_rename_pk_constraints`` is pure (inspector + execute are injected), so every
branch — no-op, rename, unexpected name, missing PK, downgrade, and the whole
19-table sweep — is exercised here without a database. The Postgres-only
dialect guard is tested by monkeypatching ``alembic.op.get_context`` (a live
Postgres run needs Docker, which this host cannot execute; see
docs/STEP_02B_REPORT.md §5).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alembic import op


def _load_0002() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0002_conversations_messages_settings.py"
    )
    spec = importlib.util.spec_from_file_location("_sahayak_migration_0002", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mig = _load_0002()


class _StubInspector:
    """``get_pk_constraint`` stub keyed by table name (``None`` = no PK)."""

    def __init__(self, pk_names: Mapping[str, str | None]) -> None:
        self._pk_names = pk_names

    def get_pk_constraint(self, table: str) -> dict[str, Any]:
        return {"name": self._pk_names.get(table)}


class _Recorder:
    """Captures ``execute`` calls so tests can assert on emitted SQL."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    def __call__(self, statement: str) -> None:
        self.sql.append(statement)


ALL_LEGACY = {table: f"{table}_pkey" for table in mig._PK_TABLES}
ALL_CONVENTIONAL = {table: f"pk_{table}" for table in mig._PK_TABLES}


def test_upgrade_is_noop_when_all_pks_already_conventional() -> None:
    """The confirmed live state: 0001 already produced ``pk_<table>`` names."""
    recorder = _Recorder()
    mig._rename_pk_constraints(_StubInspector(ALL_CONVENTIONAL), recorder, mig._PK_TABLES)
    assert recorder.sql == []


def test_upgrade_renames_legacy_names_to_convention() -> None:
    recorder = _Recorder()
    mig._rename_pk_constraints(_StubInspector(ALL_LEGACY), recorder, mig._PK_TABLES)
    assert recorder.sql == [
        f"ALTER TABLE {table} RENAME CONSTRAINT {table}_pkey TO pk_{table}"
        for table in mig._PK_TABLES
    ]


def test_upgrade_mixed_names_rename_only_legacy_and_keep_conventional() -> None:
    names = dict(ALL_CONVENTIONAL, users="users_pkey")
    recorder = _Recorder()
    mig._rename_pk_constraints(_StubInspector(names), recorder, mig._PK_TABLES)
    assert recorder.sql == ["ALTER TABLE users RENAME CONSTRAINT users_pkey TO pk_users"]


def test_upgrade_raises_on_unexpected_name() -> None:
    recorder = _Recorder()
    with pytest.raises(RuntimeError, match="refusing to blind-rename"):
        mig._rename_pk_constraints(
            _StubInspector({"users": "some_future_tool_named_this"}), recorder, ["users"]
        )
    assert recorder.sql == []


def test_upgrade_stops_at_first_error_after_doing_earlier_renames() -> None:
    recorder = _Recorder()
    names = {"users": "users_pkey", "events": "events_pk", "tasks": "tasks_pkey"}
    with pytest.raises(RuntimeError, match="'events'"):
        mig._rename_pk_constraints(_StubInspector(names), recorder, ["users", "events", "tasks"])
    assert recorder.sql == ["ALTER TABLE users RENAME CONSTRAINT users_pkey TO pk_users"]


def test_upgrade_raises_when_primary_key_missing() -> None:
    recorder = _Recorder()
    with pytest.raises(RuntimeError, match="no primary key constraint"):
        mig._rename_pk_constraints(_StubInspector({"users": None}), recorder, ["users"])
    assert recorder.sql == []


def test_downgrade_is_verify_only_noop_when_conventional() -> None:
    """Downgrade renames nothing: ``pk_<table>`` is what 0001 natively creates,
    so a database whose PKs all carry the convention names passes untouched."""
    mig._verify_pk_names(_StubInspector(ALL_CONVENTIONAL), mig._PK_TABLES)


def test_downgrade_refuses_legacy_names() -> None:
    """Seeing ``<table>_pkey`` at downgrade time means an inconsistent database;
    downgrade must restore the 0001 state, not invent legacy names."""
    with pytest.raises(RuntimeError, match="refuses to invent"):
        mig._verify_pk_names(_StubInspector(ALL_LEGACY), mig._PK_TABLES)


def test_downgrade_raises_on_unexpected_name() -> None:
    with pytest.raises(RuntimeError, match="refuses to invent"):
        mig._verify_pk_names(_StubInspector({"users": "odd"}), ["users"])


def test_downgrade_raises_when_primary_key_missing() -> None:
    with pytest.raises(RuntimeError, match="primary key 'None'"):
        mig._verify_pk_names(_StubInspector({"users": None}), ["users"])


def test_non_postgres_dialect_skips_reconciliation(monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite LITE MODE never runs this migration, and even if the reconcile
    step were reached on a non-postgres dialect the guard must return before
    any database access."""

    def _no_bind() -> None:
        raise AssertionError("op.get_bind() must not be reached on a non-postgres dialect")

    monkeypatch.setattr(
        op, "get_context", lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    )
    monkeypatch.setattr(op, "get_bind", _no_bind)
    mig._reconcile_pk_names()
    mig._reconcile_pk_names(backwards=True)
