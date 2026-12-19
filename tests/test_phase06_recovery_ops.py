"""Offline tests for operational status, heartbeat monitoring, and supervision assets."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.cloud_ops import (
    RUNTIME_STATUS_SCHEMA,
    STATUS_SCHEMA,
    main,
    monitor_state,
    runtime_status,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.db import models as _models  # noqa: F401  # register every table
from core.db.base import Base
from core.db.models import Event, Outbox, Schedule, Task
from core.db.session import build_engine

_LEDGER = (
    b'{\n  "auth_id": "synthetic-auth", "rolling_window_seconds": 86400,'
    b'\n  "used_requests": 7, "events": []\n}\n'
)
_MARKER = b'{"auth_id":"synthetic-auth","schema":"synthetic-marker"}\n'
_CANARY_MESSAGE = "PRIVATE-CANARY-MESSAGE-TEXT"
_CANARY_CHAT = "PRIVATE-CANARY-CHAT-ID"
_CANARY_GOAL = "PRIVATE-CANARY-GOAL-TEXT"
_CANARY_SLUG = "PRIVATE-CANARY-AGENT-SLUG"


async def _data_root(tmp_path: Path, *, now: datetime) -> Path:
    root = tmp_path / "live-data"
    (root / "agent-tasks" / _CANARY_SLUG).mkdir(parents=True)
    (root / "agent-tasks" / _CANARY_SLUG / "manifest.json").write_text(
        '{"ok":true,"artifacts":[]}', encoding="utf-8"
    )
    (root / "hermes-skills").mkdir(parents=True)
    (root / "state/authorization").mkdir(parents=True)
    (root / "state/llm_budget_state.json").write_bytes(b'{"synthetic":true}\n')
    (root / "state/authorization/daily_budget.json").write_bytes(_LEDGER)
    (root / "state/authorization/daily_budget.auth.json").write_bytes(_MARKER)

    naive = now.astimezone(UTC).replace(tzinfo=None)
    database = root / "sahayak.db"
    engine = build_engine(f"sqlite+aiosqlite:///{database}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all(
            [
                Outbox(
                    channel="telegram",
                    chat_id=_CANARY_CHAT,
                    payload={"text": _CANARY_MESSAGE},
                    dedupe_key="pending-canary",
                    status="pending",
                    next_try_at=naive,
                ),
                Outbox(
                    channel="telegram",
                    chat_id=_CANARY_CHAT,
                    payload={"text": _CANARY_MESSAGE},
                    dedupe_key="expired-sending-canary",
                    status="sending",
                    locked_until=naive - timedelta(minutes=10),
                ),
                Outbox(
                    channel="telegram",
                    chat_id=_CANARY_CHAT,
                    payload={"text": _CANARY_MESSAGE},
                    dedupe_key="dead-canary",
                    status="dead",
                ),
                Outbox(
                    channel="telegram",
                    chat_id=_CANARY_CHAT,
                    payload={"text": _CANARY_MESSAGE},
                    dedupe_key="sent-canary",
                    status="sent",
                ),
                Event(
                    channel="telegram",
                    channel_message_id="private-canary-event-pending",
                    payload={"text": _CANARY_MESSAGE},
                    status="pending",
                    claim_token="canary-token",
                    claimed_at=naive - timedelta(minutes=20),
                ),
                Event(
                    channel="telegram",
                    channel_message_id="private-canary-event-done",
                    payload={"text": _CANARY_MESSAGE},
                    status="processed",
                ),
                Task(
                    id="private-canary-running-task",
                    goal=_CANARY_GOAL,
                    status="running",
                    plan={"schedule_id": "private-canary-schedule"},
                    result={"text": _CANARY_MESSAGE},
                    error={},
                    token_usage={},
                ),
                Task(
                    id="private-canary-failed-task",
                    goal=_CANARY_GOAL,
                    status="failed",
                    plan={"attempts": 2},
                    result={},
                    error={"type": "RuntimeError"},
                    token_usage={},
                ),
                Schedule(
                    id="private-canary-schedule",
                    goal=_CANARY_GOAL,
                    cron="* * * * *",
                    enabled=True,
                    next_run_at=naive - timedelta(minutes=1),
                ),
            ]
        )
        await session.commit()
    await engine.dispose()
    return root


def _write_heartbeat(
    root: Path,
    *,
    when: datetime,
    state: str = "running",
    pid: int = 4242,
    schema: str = RUNTIME_STATUS_SCHEMA,
) -> Path:
    path = root / "runtime-status.json"
    payload = {
        "schema": schema,
        "service": "sahayak-lite",
        "pid": pid,
        "state": state,
        "started_at": (when - timedelta(minutes=5)).isoformat(),
        "heartbeat_at": when.isoformat(),
        "components": {"dispatcher": {"ticks": 12}},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


async def test_status_reports_aggregate_metrics_without_private_data(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    root = await _data_root(tmp_path, now=now)
    _write_heartbeat(root, when=now)
    (root / "sahayak.lock").write_text("4242", encoding="utf-8")

    result = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)

    assert result["schema"] == STATUS_SCHEMA
    assert result["ok"] is True
    assert result["failures"] == []
    assert result["database"]["available"] is True
    assert result["database"]["integrity_ok"] is True
    assert result["database"]["startup_safe"] is True
    assert result["database"]["counts_available"] is True
    assert result["outbox"]["pending"] == 1
    assert result["outbox"]["sending"] == 1
    assert result["outbox"]["sent"] == 1
    assert result["outbox"]["dead"] == 1
    assert result["outbox"]["expired_sending"] == 1
    assert result["events"]["pending"] == 1
    assert result["events"]["processed"] == 1
    assert result["events"]["stale_pending"] == 1
    assert result["tasks"]["running"] == 1
    assert result["tasks"]["failed"] == 1
    assert result["schedules"] == {"enabled": 1, "disabled": 0, "due": 1}
    assert result["runtime"]["state"] == "running"
    assert result["runtime"]["pid"] == 4242
    assert result["runtime"]["fresh"] is True
    assert result["runtime"]["heartbeat_age_seconds"] == 0.0
    assert result["lock"] == {"present": True, "pid": 4242}

    serialized = json.dumps(result, sort_keys=True)
    for private in (_CANARY_MESSAGE, _CANARY_CHAT, _CANARY_GOAL, _CANARY_SLUG, "canary-token"):
        assert private not in serialized


async def test_status_fails_closed_for_missing_stale_or_invalid_heartbeat(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    root = await _data_root(tmp_path, now=now)

    missing = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)
    assert missing["ok"] is False
    assert "runtime_status" in missing["failures"]

    _write_heartbeat(root, when=now - timedelta(minutes=10))
    stale = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)
    assert stale["ok"] is False
    assert "runtime_heartbeat_stale" in stale["failures"]
    assert stale["runtime"]["fresh"] is False
    assert stale["runtime"]["heartbeat_age_seconds"] == 600.0

    _write_heartbeat(root, when=now, state="stopping")
    stopping = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)
    assert stopping["ok"] is False
    assert "runtime_state" in stopping["failures"]

    _write_heartbeat(root, when=now, schema="unsupported-schema")
    wrong_schema = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)
    assert wrong_schema["ok"] is False
    assert "runtime_status" in wrong_schema["failures"]

    (root / "runtime-status.json").write_text("{not-json", encoding="utf-8")
    malformed = runtime_status(root, max_heartbeat_age_seconds=300.0, now=now)
    assert malformed["ok"] is False
    assert malformed["runtime"]["present"] is True
    assert "runtime_status" in malformed["failures"]


async def test_monitor_checks_heartbeat_only_when_status_file_is_configured(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    root = await _data_root(tmp_path, now=now)
    status_path = _write_heartbeat(root, when=now)

    healthy = monitor_state(
        root,
        services=("sahayak-lite.service",),
        service_checker=lambda _name: True,
        minimum_free_bytes=0,
        status_file=status_path,
        max_heartbeat_age_seconds=300.0,
    )
    assert healthy["ok"] is True
    assert healthy["runtime"]["fresh"] is True

    _write_heartbeat(root, when=now - timedelta(minutes=10))
    stale = monitor_state(
        root,
        services=("sahayak-lite.service",),
        service_checker=lambda _name: True,
        minimum_free_bytes=0,
        status_file=status_path,
        max_heartbeat_age_seconds=300.0,
    )
    assert stale["ok"] is False
    assert "runtime_heartbeat_stale" in stale["failures"]

    missing = monitor_state(
        root,
        service_checker=lambda _name: True,
        minimum_free_bytes=0,
        status_file=tmp_path / "does-not-exist.json",
        max_heartbeat_age_seconds=300.0,
    )
    assert missing["ok"] is False
    assert "runtime_status" in missing["failures"]

    # Existing deployments that do not pass --status-file keep the old contract.
    legacy = monitor_state(
        root,
        services=("sahayak-lite.service",),
        service_checker=lambda _name: True,
        minimum_free_bytes=0,
    )
    assert legacy["ok"] is True
    assert legacy["runtime"] is None


async def test_status_and_monitor_cli_report_unhealthy_state_without_private_data(
    tmp_path: Path, capsys: Any
) -> None:
    now = datetime.now(UTC)
    root = await _data_root(tmp_path, now=now)
    _write_heartbeat(root, when=now)

    assert main(["status", "--data-root", str(root), "--max-heartbeat-age-seconds", "300"]) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["ok"] is True
    for private in (_CANARY_MESSAGE, _CANARY_CHAT, _CANARY_GOAL, _CANARY_SLUG):
        assert private not in output

    _write_heartbeat(root, when=now - timedelta(minutes=10))
    assert main(["status", "--data-root", str(root), "--max-heartbeat-age-seconds", "300"]) == 1
    unhealthy = json.loads(capsys.readouterr().out)
    assert unhealthy["ok"] is False
    assert "runtime_heartbeat_stale" in unhealthy["failures"]

    assert (
        main(
            [
                "monitor",
                "--data-root",
                str(root),
                "--minimum-free-bytes",
                "0",
                "--status-file",
                str(root / "runtime-status.json"),
                "--max-heartbeat-age-seconds",
                "300",
            ]
        )
        == 1
    )
    monitor_output = json.loads(capsys.readouterr().out)
    assert monitor_output["ok"] is False
    assert "runtime_heartbeat_stale" in monitor_output["failures"]

    assert main(["status", "--data-root", str(tmp_path / "missing-root")]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False


def test_operations_assets_configure_watchdog_and_heartbeat_monitoring() -> None:
    repo = Path(__file__).resolve().parents[1]
    monitor_unit = (repo / "deploy/cloud/operations/sahayak-monitor.service").read_text(
        encoding="utf-8"
    )
    assert "--status-file /var/lib/sahayak/data/runtime-status.json" in monitor_unit
    assert "--max-heartbeat-age-seconds 300" in monitor_unit

    dropin = (repo / "deploy/cloud/operations/sahayak-lite.service.d/watchdog.conf").read_text(
        encoding="utf-8"
    )
    assert "WatchdogSec=120" in dropin
    assert "NotifyAccess=main" in dropin


def test_validate_auth_pair_cli_accepts_valid_and_refuses_invalid(
    tmp_path: Path, capsys: Any
) -> None:
    ledger = tmp_path / "daily_budget.json"
    marker = tmp_path / "daily_budget.auth.json"
    ledger.write_bytes(_LEDGER)
    marker.write_bytes(_MARKER)
    assert main(["validate-auth-pair", "--ledger", str(ledger), "--marker", str(marker)]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output == {
        "ok": True,
        "schema": "sahayak.phase06.authorization-pair.v1",
    }

    marker.write_bytes(b'{"auth_id":"different"}\n')
    assert main(["validate-auth-pair", "--ledger", str(ledger), "--marker", str(marker)]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False
    assert "do not" in error["error"] or "disagree" in error["error"]

    assert (
        main(
            [
                "validate-auth-pair",
                "--ledger",
                str(tmp_path / "missing.json"),
                "--marker",
                str(marker),
            ]
        )
        == 2
    )
    missing = json.loads(capsys.readouterr().out)
    assert missing["ok"] is False
