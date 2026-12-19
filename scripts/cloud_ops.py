#!/usr/bin/env python3
"""Offline-safe backup, disposable restore rehearsal, and monitoring for Lite VPS state."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

# Direct execution puts scripts/ on sys.path; add only this source tree explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.persistence_audit import (
    PersistenceAuditError,
    audit_sqlite,
    require_startup_safe,
)

SCHEMA = "sahayak.phase06.backup.v1"
HEALTH_SCHEMA = "sahayak.phase06.health.v1"
STATUS_SCHEMA = "sahayak.phase06.status.v1"
RUNTIME_STATUS_SCHEMA = "sahayak.phase06.runtime-status.v1"
DEFAULT_STATUS_FILE = "runtime-status.json"
DEFAULT_HEARTBEAT_MAX_AGE_SECONDS = 300.0
_RUNTIME_STATES = {"starting", "running", "stopping", "stopped"}
REQUIRED_FILES = (
    Path("state/llm_budget_state.json"),
    Path("state/authorization/daily_budget.json"),
    Path("state/authorization/daily_budget.auth.json"),
)
REQUIRED_DIRECTORIES = (Path("agent-tasks"), Path("hermes-skills"))


def _configured_relative(env_name: str, fallback: str) -> Path:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return Path(fallback)
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise CloudOpsError(f"{env_name} must be an absolute path")
    parts = candidate.parts
    if "state" not in parts:
        raise CloudOpsError(f"{env_name} must point under a state directory")
    start = len(parts) - 1 - parts[::-1].index("state")
    relative = Path(*parts[start:])
    _check_portable_name(relative)
    return relative


def _required_files() -> tuple[tuple[Path, ...], Path, Path]:
    """Resolve active ledger/marker and app-budget paths, keeping old paths as fallback."""
    ledger = _configured_relative("SAHAYAK_BRIDGE_LEDGER", "state/authorization/daily_budget.json")
    if not os.environ.get("SAHAYAK_BRIDGE_LEDGER", "").strip():
        ledger = _configured_relative("SAHAYAK_TASK_LEDGER", ledger.as_posix())
    if ledger.suffix != ".json":
        raise CloudOpsError("SAHAYAK_BRIDGE_LEDGER must end in .json")
    marker = ledger.with_suffix(".auth.json")
    app_budget = _configured_relative("LLM_BUDGET_STATE_PATH", "state/llm_budget_state.json")
    return (app_budget, ledger, marker), ledger, marker


FORBIDDEN_PARTS = {".env", ".env.local", "auth.json", "credentials.json"}
FORBIDDEN_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".token"}


class CloudOpsError(RuntimeError):
    """A safety or integrity check failed without modifying live state."""


def _absolute(path: str | Path, label: str) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise CloudOpsError(f"{label} must be an absolute path")
    return candidate


def _existing_real_directory(path: str | Path, label: str) -> Path:
    candidate = _absolute(path, label)
    if candidate.is_symlink():
        raise CloudOpsError(f"{label} must not be a symbolic link")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise CloudOpsError(f"{label} must be an existing directory")
    return resolved


def _new_child(parent: Path, prefix: str) -> Path:
    if not parent.is_absolute() or not parent.is_dir():
        raise CloudOpsError("destination parent must be an existing absolute directory")
    if parent.is_symlink():
        raise CloudOpsError("destination parent must not be a symbolic link")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return parent / f"{prefix}-{stamp}-{secrets.token_hex(4)}"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_record(path: Path, data: bytes) -> dict[str, Any]:
    return {"path": path.as_posix(), "size": len(data), "sha256": _sha256(data)}


def _check_portable_name(relative: Path) -> None:
    parts = PurePosixPath(relative.as_posix())
    if parts.is_absolute() or ".." in parts.parts or not parts.parts:
        raise CloudOpsError("unsafe relative path in persistent state")
    for part in parts.parts:
        lowered = part.lower()
        if lowered in FORBIDDEN_PARTS or lowered.startswith(".env."):
            raise CloudOpsError("credential files are excluded from portable backups")
        if Path(lowered).suffix in FORBIDDEN_SUFFIXES:
            raise CloudOpsError("credential-like files are excluded from portable backups")
        if any(word in lowered for word in ("credential", "password", "secret")):
            raise CloudOpsError("credential-like files are excluded from portable backups")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with path.open("xb") as handle:
        handle.write(data)
    path.chmod(0o600)


def _verify_authorization_pair(ledger_bytes: bytes, marker_bytes: bytes) -> None:
    try:
        ledger = json.loads(ledger_bytes)
        marker = json.loads(marker_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CloudOpsError("rolling authorization pair is unreadable") from exc
    if not isinstance(ledger, dict) or not isinstance(marker, dict):
        raise CloudOpsError("rolling authorization pair must contain JSON objects")
    auth_id = ledger.get("auth_id")
    if not isinstance(auth_id, str) or not auth_id or marker.get("auth_id") != auth_id:
        raise CloudOpsError("rolling authorization ledger and marker disagree")
    if ledger.get("rolling_window_seconds") != 86_400:
        raise CloudOpsError("normal-operation backup requires the rolling 24-hour ledger")
    # Deliberately no write, normalization, renewal, deadline, or marker operation.
    # The exact bytes read here are the bytes stored in the backup.


def _copy_regular_file(source: Path, relative: Path, destination_root: Path) -> dict[str, Any]:
    _check_portable_name(relative)
    if source.is_symlink() or not source.is_file():
        raise CloudOpsError("persistent state contains a non-regular or symbolic-link file")
    before = source.stat()
    data = source.read_bytes()
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise CloudOpsError("persistent file changed while it was being backed up")
    _write_private(destination_root / relative, data)
    return _file_record(relative, data)


def _copy_tree(source_root: Path, relative: Path, destination_root: Path) -> list[dict[str, Any]]:
    source = source_root / relative
    if source.is_symlink() or not source.is_dir():
        raise CloudOpsError(f"required persistent directory is unavailable: {relative.as_posix()}")
    records: list[dict[str, Any]] = []
    for root, directories, files in os.walk(source, followlinks=False):
        root_path = Path(root)
        for name in directories:
            child = root_path / name
            if child.is_symlink():
                raise CloudOpsError("persistent state contains a symbolic-link directory")
        for name in files:
            item = root_path / name
            item_relative = item.relative_to(source_root)
            records.append(_copy_regular_file(item, item_relative, destination_root))
    (destination_root / relative).mkdir(parents=True, exist_ok=True)
    (destination_root / relative).chmod(0o700)
    return records


def _sqlite_online_backup(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise CloudOpsError("required SQLite database is unavailable")
    try:
        source_db = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise CloudOpsError("SQLite source could not be opened read-only") from exc
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.parent.chmod(0o700)
    destination_db: sqlite3.Connection | None = None
    try:
        source_db.execute("PRAGMA query_only = ON")
        destination_db = sqlite3.connect(destination)
        source_db.backup(destination_db)
        destination_db.close()
        destination_db = None
        destination.chmod(0o600)
    except sqlite3.Error as exc:
        raise CloudOpsError("SQLite online backup failed") from exc
    finally:
        if destination_db is not None:
            destination_db.close()
        source_db.close()
    try:
        require_startup_safe(audit_sqlite(destination))
    except PersistenceAuditError as exc:
        raise CloudOpsError("backed-up SQLite database failed verification") from exc


def create_backup(data_root: str | Path, backup_parent: str | Path) -> dict[str, Any]:
    """Create one new private backup; never overwrite or prune an existing backup."""

    source_root = _existing_real_directory(data_root, "data root")
    parent = _existing_real_directory(backup_parent, "backup parent")
    if source_root == parent or source_root in parent.parents:
        raise CloudOpsError("backup destination must be outside the live data root")
    database = source_root / "sahayak.db"
    require_startup_safe(audit_sqlite(database))
    required_files, ledger_rel, marker_rel = _required_files()
    for relative in required_files:
        if not (source_root / relative).is_file():
            raise CloudOpsError(f"required persistent file is missing: {relative.as_posix()}")
    for relative in REQUIRED_DIRECTORIES:
        if not (source_root / relative).is_dir():
            raise CloudOpsError(f"required persistent directory is missing: {relative.as_posix()}")

    final = _new_child(parent, "backup")
    # Exclusive creation prevents overwrite even if another operator chooses the
    # same destination. The manifest is written last: an interrupted directory is
    # never selected as a completed backup and is never silently deleted.
    final.mkdir(mode=0o700)
    records: list[dict[str, Any]] = []
    _sqlite_online_backup(database, final / "sahayak.db")
    records.append(_file_record(Path("sahayak.db"), (final / "sahayak.db").read_bytes()))
    for relative in required_files:
        source = source_root / relative
        if relative == ledger_rel:
            marker = source_root / marker_rel
            _verify_authorization_pair(source.read_bytes(), marker.read_bytes())
        records.append(_copy_regular_file(source, relative, final))
    for relative in REQUIRED_DIRECTORIES:
        records.extend(_copy_tree(source_root, relative, final))
    records.sort(key=lambda item: item["path"])
    report = audit_sqlite(final / "sahayak.db")
    manifest = {
        "schema": SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "database_integrity_ok": report["integrity_ok"],
        "foreign_key_violations": report["foreign_key_violations"],
        "files": records,
    }
    _write_private(
        final / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
    )
    return {"ok": True, "backup": str(final), "files": len(records), "schema": SCHEMA}


def _validated_backup(backup: str | Path) -> tuple[Path, dict[str, Any]]:
    root = _existing_real_directory(backup, "backup")
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise CloudOpsError("backup manifest is missing")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CloudOpsError("backup manifest is unreadable") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise CloudOpsError("unsupported backup manifest")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise CloudOpsError("backup contains no persistent-state records")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise CloudOpsError("invalid backup file record")
        relative = Path(str(item.get("path") or ""))
        _check_portable_name(relative)
        key = relative.as_posix()
        if key in seen:
            raise CloudOpsError("duplicate backup file record")
        seen.add(key)
        source = root / relative
        if source.is_symlink() or not source.is_file():
            raise CloudOpsError("backup file is missing or not regular")
        data = source.read_bytes()
        if item.get("sha256") != _sha256(data) or item.get("size") != len(data):
            raise CloudOpsError("backup file checksum verification failed")
    required_files, ledger_rel, marker_rel = _required_files()
    required = {Path("sahayak.db"), *required_files}
    if not required.issubset({Path(name) for name in seen}):
        raise CloudOpsError("backup omits required persistent state")
    _verify_authorization_pair(
        (root / ledger_rel).read_bytes(),
        (root / marker_rel).read_bytes(),
    )
    return root, manifest


def rehearse_restore(backup: str | Path, target_parent: str | Path) -> dict[str, Any]:
    """Verify and restore into a NEW directory; existing/live targets are never touched."""

    root, manifest = _validated_backup(backup)
    parent = _existing_real_directory(target_parent, "rehearsal parent")
    target = _new_child(parent, "restore-rehearsal")
    target.mkdir(mode=0o700)
    for item in manifest["files"]:
        relative = Path(item["path"])
        data = (root / relative).read_bytes()
        _write_private(target / relative, data)
    report = audit_sqlite(target / "sahayak.db")
    require_startup_safe(report)
    result = {
        "ok": True,
        "schema": "sahayak.phase06.restore-rehearsal.v1",
        "source_backup": str(root),
        "disposable_target": str(target),
        "verified_files": len(manifest["files"]),
        "database_integrity_ok": report["integrity_ok"],
        "foreign_key_violations": report["foreign_key_violations"],
        "live_state_modified": False,
    }
    _write_private(
        target / "rehearsal-result.json",
        (json.dumps(result, indent=2, sort_keys=True) + "\n").encode(),
    )
    return result


def latest_backup(backup_parent: str | Path) -> Path:
    parent = _existing_real_directory(backup_parent, "backup parent")
    candidates = sorted(
        (path for path in parent.glob("backup-*") if (path / "manifest.json").is_file()),
        key=lambda path: path.name,
        reverse=True,
    )
    if not candidates:
        raise CloudOpsError("no completed backup is available")
    return candidates[0]


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _sqlite_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _empty_counts() -> dict[str, dict[str, int]]:
    return {
        "outbox": {
            "pending": 0,
            "sending": 0,
            "sent": 0,
            "dead": 0,
            "failed": 0,
            "expired_sending": 0,
        },
        "events": {
            "pending": 0,
            "processed": 0,
            "failed": 0,
            "ignored": 0,
            "stale_pending": 0,
        },
        "tasks": {
            "queued": 0,
            "planning": 0,
            "running": 0,
            "waiting_approval": 0,
            "verifying": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
        },
        "schedules": {"enabled": 0, "disabled": 0, "due": 0},
    }


def _prepare_sqlite_parameters(now: datetime) -> tuple[str, str]:
    """Return (now, event lease cutoff) strings for read-only SQLite queries."""
    current = _sqlite_utc(now)
    cutoff = _sqlite_utc(now - timedelta(seconds=600))
    return current, cutoff


def _read_only_counts(database: Path, now: datetime) -> dict[str, dict[str, int]]:
    """Return aggregate/status metadata only; never select payload/text columns."""
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        connection.execute("PRAGMA query_only = ON")
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        counts = _empty_counts()
        now_text, cutoff_text = _prepare_sqlite_parameters(now)
        if "outbox" in present:
            outbox = counts["outbox"]
            for status, count in connection.execute(
                "SELECT status, COUNT(*) FROM outbox WHERE status IS NOT NULL GROUP BY status"
            ):
                outbox[str(status)] = int(count)
            outbox_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(outbox)")
            }
            if "locked_until" in outbox_columns:
                expired = connection.execute(
                    "SELECT COUNT(*) FROM outbox WHERE status = 'sending' AND "
                    "(locked_until IS NULL OR julianday(locked_until) < julianday(?))",
                    (now_text,),
                ).fetchone()[0]
            else:
                expired = connection.execute(
                    "SELECT COUNT(*) FROM outbox WHERE status = 'sending'"
                ).fetchone()[0]
            outbox["expired_sending"] = int(expired)
        if "events" in present:
            events = counts["events"]
            for status, count in connection.execute(
                "SELECT status, COUNT(*) FROM events WHERE status IS NOT NULL GROUP BY status"
            ):
                events[str(status)] = int(count)
            event_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(events)")}
            if "claim_token" in event_columns and "claimed_at" in event_columns:
                stale = connection.execute(
                    "SELECT COUNT(*) FROM events WHERE status = 'pending' AND "
                    "(claim_token IS NULL OR claimed_at IS NULL OR julianday(claimed_at) < julianday(?))",
                    (cutoff_text,),
                ).fetchone()[0]
            else:
                stale = connection.execute(
                    "SELECT COUNT(*) FROM events WHERE status = 'pending'"
                ).fetchone()[0]
            events["stale_pending"] = int(stale)
        if "tasks" in present:
            tasks = counts["tasks"]
            for status, count in connection.execute(
                "SELECT status, COUNT(*) FROM tasks WHERE status IS NOT NULL GROUP BY status"
            ):
                tasks[str(status)] = int(count)
        if "schedules" in present:
            schedules = counts["schedules"]
            schedules["enabled"] = int(
                connection.execute("SELECT COUNT(*) FROM schedules WHERE enabled = 1").fetchone()[0]
            )
            schedules["disabled"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM schedules WHERE enabled IS NULL OR enabled = 0"
                ).fetchone()[0]
            )
            schedules["due"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM schedules WHERE enabled = 1 AND next_run_at IS NOT NULL "
                    "AND julianday(next_run_at) <= julianday(?)",
                    (now_text,),
                ).fetchone()[0]
            )
        return counts
    finally:
        connection.close()


def _parse_runtime_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("heartbeat_at is missing")
    candidate = value.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    parsed = datetime.fromisoformat(candidate)
    if parsed.tzinfo is None:
        raise ValueError("heartbeat_at must include a timezone")
    return parsed.astimezone(UTC)


def _inspect_runtime_status(
    status_path: Path, *, max_age_seconds: float, now: datetime
) -> tuple[dict[str, Any], list[str]]:
    """Validate read-only heartbeat metadata without echoing file content."""
    info: dict[str, Any] = {
        "path": str(status_path),
        "present": False,
        "state": None,
        "pid": None,
        "heartbeat_at": None,
        "heartbeat_age_seconds": None,
        "fresh": False,
    }
    failures: list[str] = []
    if status_path.is_symlink():
        failures.append("runtime_status")
        return info, failures
    try:
        if not status_path.is_file():
            failures.append("runtime_status")
            return info, failures
        if status_path.stat().st_size > 1024 * 1024:
            failures.append("runtime_status")
            return info, failures
        raw = status_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        failures.append("runtime_status")
        return info, failures
    info["present"] = True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        failures.append("runtime_status")
        return info, failures
    if not isinstance(data, dict) or data.get("schema") != RUNTIME_STATUS_SCHEMA:
        failures.append("runtime_status")
        return info, failures
    state = data.get("state")
    pid = data.get("pid")
    if (
        not isinstance(state, str)
        or state not in _RUNTIME_STATES
        or isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
    ):
        failures.append("runtime_status")
        return info, failures
    try:
        heartbeat = _parse_runtime_timestamp(data.get("heartbeat_at"))
    except ValueError:
        failures.append("runtime_status")
        return info, failures
    age = (now - heartbeat).total_seconds()
    if age < -60.0:
        failures.append("runtime_status")
        return info, failures
    info.update(
        {
            "state": state,
            "pid": pid,
            "heartbeat_at": heartbeat.isoformat(),
            "heartbeat_age_seconds": round(age, 3),
            "fresh": age <= max_age_seconds,
        }
    )
    if state != "running":
        failures.append("runtime_state")
    if not info["fresh"]:
        failures.append("runtime_heartbeat_stale")
    return info, failures


def runtime_status(
    data_root: str | Path,
    *,
    status_file: str | Path | None = None,
    max_heartbeat_age_seconds: float = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only operational JSON: aggregate status only, never secrets or message data."""
    root = _existing_real_directory(data_root, "data root")
    if not math.isfinite(max_heartbeat_age_seconds) or max_heartbeat_age_seconds <= 0:
        raise CloudOpsError("max heartbeat age must be a positive number")
    current = _as_utc(now)
    status_path = (
        root / DEFAULT_STATUS_FILE if status_file is None else _absolute(status_file, "status file")
    )
    failures: list[str] = []
    database: dict[str, Any] = {
        "available": False,
        "integrity_ok": False,
        "foreign_key_violations": None,
        "startup_safe": False,
        "missing_tables": [],
        "counts_available": False,
    }
    try:
        report = audit_sqlite(root / "sahayak.db")
        database.update(
            {
                "available": True,
                "integrity_ok": bool(report["integrity_ok"]),
                "foreign_key_violations": report["foreign_key_violations"],
                "startup_safe": bool(report["startup_safe"]),
                "missing_tables": report.get("missing_tables", []),
            }
        )
        require_startup_safe(report)
    except (OSError, PersistenceAuditError, sqlite3.Error):
        failures.append("sqlite")
    counts = _empty_counts()
    try:
        counts = _read_only_counts(root / "sahayak.db", current)
        database["counts_available"] = True
    except (OSError, sqlite3.Error):
        if "sqlite" not in failures:
            failures.append("sqlite")
    runtime_info, runtime_failures = _inspect_runtime_status(
        status_path, max_age_seconds=float(max_heartbeat_age_seconds), now=current
    )
    failures.extend(runtime_failures)
    lock_info: dict[str, Any] = {"present": False, "pid": None}
    lock_path = root / "sahayak.lock"
    if lock_path.is_file() and not lock_path.is_symlink():
        lock_info["present"] = True
        try:
            lock_pid = int(lock_path.read_text(encoding="utf-8").strip() or "0")
            lock_info["pid"] = lock_pid if lock_pid > 0 else None
        except (OSError, ValueError):
            pass
    unique_failures = list(dict.fromkeys(failures))
    return {
        "schema": STATUS_SCHEMA,
        "ok": not unique_failures,
        "generated_at": current.isoformat(),
        "failures": unique_failures,
        "database": database,
        "outbox": counts["outbox"],
        "events": counts["events"],
        "tasks": counts["tasks"],
        "schedules": counts["schedules"],
        "runtime": runtime_info,
        "lock": lock_info,
    }


def monitor_state(
    data_root: str | Path,
    *,
    services: tuple[str, ...] = (),
    service_checker: Callable[[str], bool] | None = None,
    minimum_free_bytes: int = 512 * 1024 * 1024,
    check_hermes_config: bool = False,
    status_file: str | Path | None = None,
    max_heartbeat_age_seconds: float = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Read-only health checks; nonzero CLI status makes systemd/journal failure visible."""

    root = _existing_real_directory(data_root, "data root")
    failures: list[str] = []
    try:
        report = audit_sqlite(root / "sahayak.db")
        require_startup_safe(report)
    except (OSError, PersistenceAuditError):
        report = {}
        failures.append("sqlite")
    required_files, ledger_rel, marker_rel = _required_files()
    for relative in (*required_files, *REQUIRED_DIRECTORIES):
        if not (root / relative).exists():
            failures.append(f"missing:{relative.as_posix()}")
    try:
        _verify_authorization_pair(
            (root / ledger_rel).read_bytes(),
            (root / marker_rel).read_bytes(),
        )
    except (OSError, CloudOpsError):
        failures.append("authorization_pair")
    runtime_info: dict[str, Any] | None = None
    if status_file is not None:
        if not math.isfinite(max_heartbeat_age_seconds) or max_heartbeat_age_seconds <= 0:
            raise CloudOpsError("max heartbeat age must be a positive number")
        status_path = _absolute(status_file, "status file")
        runtime_info, runtime_failures = _inspect_runtime_status(
            status_path,
            max_age_seconds=float(max_heartbeat_age_seconds),
            now=datetime.now(UTC),
        )
        failures.extend(runtime_failures)
    if check_hermes_config:
        try:
            from apps.agent_tasks import AgentTaskConfig

            task_config = AgentTaskConfig.from_env()
            if not task_config.enabled or task_config.token_file.stat().st_size <= 0:
                failures.append("hermes_task_configuration")
        except (ImportError, OSError, ValueError, RuntimeError):
            failures.append("hermes_task_configuration")
    free_bytes = shutil.disk_usage(root).free
    if free_bytes < minimum_free_bytes:
        failures.append("disk_space")

    def check_service(name: str) -> bool:
        completed = subprocess.run(
            ["systemctl", "is-active", "--quiet", name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
        )
        return completed.returncode == 0

    checker = service_checker or check_service
    inactive: list[str] = []
    for service in services:
        try:
            active = checker(service)
        except (OSError, subprocess.SubprocessError):
            active = False
        if not active:
            inactive.append(service)
    if inactive:
        failures.append("inactive_services")
    return {
        "schema": HEALTH_SCHEMA,
        "ok": not failures,
        "failures": failures,
        "database_integrity_ok": bool(report.get("integrity_ok")),
        "foreign_key_violations": report.get("foreign_key_violations"),
        "free_bytes": free_bytes,
        "inactive_services": inactive,
        "runtime": runtime_info,
    }


def validate_authorization_pair(ledger: str | Path, marker: str | Path) -> dict[str, Any]:
    """Read-only structural check of the unchanged rolling authorization pair."""
    ledger_path = _absolute(ledger, "authorization ledger")
    marker_path = _absolute(marker, "authorization marker")
    for path in (ledger_path, marker_path):
        if path.is_symlink() or not path.is_file():
            raise CloudOpsError("authorization ledger or marker is missing or not a regular file")
    try:
        ledger_bytes = ledger_path.read_bytes()
        marker_bytes = marker_path.read_bytes()
    except OSError as exc:
        raise CloudOpsError("authorization ledger or marker is unreadable") from exc
    _verify_authorization_pair(ledger_bytes, marker_bytes)
    return {"ok": True, "schema": "sahayak.phase06.authorization-pair.v1"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    pair = subparsers.add_parser("validate-auth-pair")
    pair.add_argument("--ledger", required=True)
    pair.add_argument("--marker", required=True)
    backup = subparsers.add_parser("backup")
    backup.add_argument("--data-root", required=True)
    backup.add_argument("--backup-dir", required=True)
    rehearse = subparsers.add_parser("rehearse")
    source = rehearse.add_mutually_exclusive_group(required=True)
    source.add_argument("--backup")
    source.add_argument("--backup-dir")
    rehearse.add_argument("--target-parent", required=True)
    monitor = subparsers.add_parser("monitor")
    monitor.add_argument("--data-root", required=True)
    monitor.add_argument("--services", default="")
    monitor.add_argument("--minimum-free-bytes", type=int, default=512 * 1024 * 1024)
    monitor.add_argument("--check-hermes-config", action="store_true")
    monitor.add_argument("--status-file", default="")
    monitor.add_argument(
        "--max-heartbeat-age-seconds",
        type=float,
        default=DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    )
    status = subparsers.add_parser("status")
    status.add_argument("--data-root", required=True)
    status.add_argument("--status-file", default="")
    status.add_argument(
        "--max-heartbeat-age-seconds",
        type=float,
        default=DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "validate-auth-pair":
            result = validate_authorization_pair(args.ledger, args.marker)
        elif args.command == "backup":
            result = create_backup(args.data_root, args.backup_dir)
        elif args.command == "rehearse":
            backup = args.backup or latest_backup(args.backup_dir)
            result = rehearse_restore(backup, args.target_parent)
        elif args.command == "status":
            result = runtime_status(
                args.data_root,
                status_file=args.status_file or None,
                max_heartbeat_age_seconds=args.max_heartbeat_age_seconds,
            )
        else:
            services = tuple(name.strip() for name in args.services.split(",") if name.strip())
            result = monitor_state(
                args.data_root,
                services=services,
                check_hermes_config=args.check_hermes_config,
                status_file=args.status_file or None,
                max_heartbeat_age_seconds=args.max_heartbeat_age_seconds,
            )
    except (CloudOpsError, OSError, PersistenceAuditError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
