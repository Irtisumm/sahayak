"""Disposable-only tests for permanent VPS backup, restore rehearsal, and monitoring."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from scripts.cloud_ops import (
    CloudOpsError,
    create_backup,
    latest_backup,
    monitor_state,
    rehearse_restore,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.db import models as _models  # noqa: F401  # register every table
from core.db.base import Base
from core.db.session import build_engine

_LEDGER = (
    b'{\n  "auth_id": "synthetic-auth", "rolling_window_seconds": 86400,'
    b'\n  "used_requests": 7, "events": []\n}\n'
)
_MARKER = b'{"auth_id":"synthetic-auth","schema":"synthetic-marker"}\n'


async def _persistent_state(tmp_path: Path) -> Path:
    root = tmp_path / "live-data"
    (root / "agent-tasks/task-synthetic/nested").mkdir(parents=True)
    (root / "agent-tasks/task-synthetic/nested/report.pdf").write_bytes(b"synthetic pdf")
    (root / "agent-tasks/task-synthetic/manifest.json").write_text(
        '{"ok":true,"artifacts":[]}', encoding="utf-8"
    )
    (root / "hermes-skills/learned-skill").mkdir(parents=True)
    (root / "hermes-skills/learned-skill/SKILL.md").write_text(
        "---\nname: learned-skill\n---\nSynthetic skill\n", encoding="utf-8"
    )
    (root / "state/authorization").mkdir(parents=True)
    (root / "state/llm_budget_state.json").write_bytes(b'{"synthetic":true}\n')
    (root / "state/authorization/daily_budget.json").write_bytes(_LEDGER)
    (root / "state/authorization/daily_budget.auth.json").write_bytes(_MARKER)
    database = root / "sahayak.db"
    engine = build_engine(f"sqlite+aiosqlite:///{database}")
    async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.exec_driver_sql(
            "INSERT INTO outbox (channel, chat_id, payload, dedupe_key, status, attempts) "
            "VALUES ('telegram', 'owner', '{\"text\":\"private\"}', 'synthetic', 'sent', 1)"
        )
    await engine.dispose()
    return root


def _hash_tree(root: Path) -> dict[str, str]:
    # Read-only SQLite connections may create empty WAL shared-memory sidecars.
    # They are runtime files, not persistent backup content; the DB itself and
    # every persistent payload must remain byte-identical.
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and path.name not in {"sahayak.db-shm", "sahayak.db-wal"}
    }


async def test_online_backup_and_disposable_restore_preserve_all_persistent_state(
    tmp_path: Path,
) -> None:
    root = await _persistent_state(tmp_path)
    backup_parent = tmp_path / "backups"
    rehearsal_parent = tmp_path / "rehearsals"
    backup_parent.mkdir()
    rehearsal_parent.mkdir()
    live_before = _hash_tree(root)

    result = create_backup(root, backup_parent)

    assert result["ok"] is True
    backup = Path(result["backup"])
    assert latest_backup(backup_parent) == backup
    assert (backup / "state/authorization/daily_budget.json").read_bytes() == _LEDGER
    assert (backup / "state/authorization/daily_budget.auth.json").read_bytes() == _MARKER
    assert (backup / "hermes-skills/learned-skill/SKILL.md").is_file()
    assert (
        backup / "agent-tasks/task-synthetic/nested/report.pdf"
    ).read_bytes() == b"synthetic pdf"
    assert _hash_tree(root) == live_before

    restored = rehearse_restore(backup, rehearsal_parent)

    assert restored["ok"] is True
    assert restored["live_state_modified"] is False
    target = Path(restored["disposable_target"])
    assert target != root and root not in target.parents
    assert (target / "state/authorization/daily_budget.json").read_bytes() == _LEDGER
    assert (
        target / "agent-tasks/task-synthetic/nested/report.pdf"
    ).read_bytes() == b"synthetic pdf"
    assert (target / "rehearsal-result.json").is_file()
    assert _hash_tree(root) == live_before


async def test_restore_rehearsal_detects_tampering_without_touching_live_state(
    tmp_path: Path,
) -> None:
    root = await _persistent_state(tmp_path)
    backup_parent = tmp_path / "backups"
    rehearsal_parent = tmp_path / "rehearsals"
    backup_parent.mkdir()
    rehearsal_parent.mkdir()
    backup = Path(create_backup(root, backup_parent)["backup"])
    live_before = _hash_tree(root)
    (backup / "agent-tasks/task-synthetic/nested/report.pdf").write_bytes(b"tampered")

    with pytest.raises(CloudOpsError, match="checksum"):
        rehearse_restore(backup, rehearsal_parent)

    assert list(rehearsal_parent.iterdir()) == []
    assert _hash_tree(root) == live_before


async def test_backup_refuses_credential_files_instead_of_silently_omitting_them(
    tmp_path: Path,
) -> None:
    root = await _persistent_state(tmp_path)
    (root / "agent-tasks/task-synthetic/upstream.key").write_bytes(b"synthetic-not-a-real-key")
    backup_parent = tmp_path / "backups"
    backup_parent.mkdir()

    with pytest.raises(CloudOpsError, match="credential"):
        create_backup(root, backup_parent)

    assert list(backup_parent.glob("backup-*/manifest.json")) == []
    assert (root / "agent-tasks/task-synthetic/upstream.key").read_bytes() == (
        b"synthetic-not-a-real-key"
    )


async def test_backup_refuses_a_nonrolling_or_mismatched_authorization_pair(
    tmp_path: Path,
) -> None:
    root = await _persistent_state(tmp_path)
    ledger = root / "state/authorization/daily_budget.json"
    original = ledger.read_bytes()
    ledger.write_bytes(original.replace(b'"rolling_window_seconds": 86400', b'"deadline": 1'))
    backup_parent = tmp_path / "backups"
    backup_parent.mkdir()

    with pytest.raises(CloudOpsError, match="rolling 24-hour"):
        create_backup(root, backup_parent)

    assert ledger.read_bytes() != original  # only the synthetic test fixture was changed
    assert list(backup_parent.glob("backup-*/manifest.json")) == []


async def test_monitor_reports_real_service_and_filesystem_failures(tmp_path: Path) -> None:
    root = await _persistent_state(tmp_path)

    healthy = monitor_state(
        root,
        services=("sahayak-lite.service", "sahayak-bridge.service"),
        service_checker=lambda _name: True,
        minimum_free_bytes=0,
    )
    unhealthy = monitor_state(
        root,
        services=("sahayak-lite.service", "sahayak-bridge.service"),
        service_checker=lambda name: name != "sahayak-bridge.service",
        minimum_free_bytes=0,
    )

    assert healthy["ok"] is True
    assert healthy["database_integrity_ok"] is True
    assert unhealthy["ok"] is False
    assert unhealthy["inactive_services"] == ["sahayak-bridge.service"]
    assert "inactive_services" in unhealthy["failures"]


async def test_monitor_fails_closed_when_hermes_prerequisites_are_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = await _persistent_state(tmp_path)
    runner = tmp_path / "run_acceptance.py"
    runner.write_text("# synthetic runner\n", encoding="utf-8")
    token = tmp_path / "hermes-worker.token"
    token.write_text("synthetic-scoped-token\n", encoding="utf-8")
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(root / "agent-tasks"))
    monkeypatch.setenv("SAHAYAK_TASK_LEDGER", str(root / "state/authorization/daily_budget.json"))
    monkeypatch.setenv("SAHAYAK_TASK_NETWORK", "sahayak-hermes-internal")
    monkeypatch.setenv("SAHAYAK_TASK_BRIDGE_URL", "http://172.30.0.2:8791/v1")
    monkeypatch.setenv("SAHAYAK_TASK_RESEARCH_PROXY", "http://172.30.0.3:3128")
    monkeypatch.setenv("SAHAYAK_TASK_SKILLS_DIR", str(root / "hermes-skills"))

    ready = monitor_state(root, minimum_free_bytes=0, check_hermes_config=True)
    assert ready["ok"] is True

    token.write_text("", encoding="utf-8")
    not_ready = monitor_state(root, minimum_free_bytes=0, check_hermes_config=True)
    assert not_ready["ok"] is False
    assert "hermes_task_configuration" in not_ready["failures"]
