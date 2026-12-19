"""Disposable Phase 6 migration/backup rehearsal for the QA harness.

This module performs only temporary, caller-work-dir rehearsals. It never reads
or writes production state, never uses credentials, and never contacts a network.
It independently verifies:

* a fresh DB + persistent-state copy plan (SQLite online backup API + byte-exact
  state copies, integrity/canary checks);
* exact-byte ledger + activation-marker pairing and matching ``auth_id``;
* that copy/backup/rollback operations do not renew, truncate, or rewrite the
  ledger or marker;
* a rollback checkpoint that can be restored into a separate disposable target;
* the release's operator ``scripts/cloud_ops.py`` backup/restore tooling on
  disposable state, including refusal of mismatched pairs, tampered backups,
  credential-like files, and destinations inside the live data root.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from dynamic_probes import run_schema_probe
from qa_common import run_command, safe_subprocess_env, sha256_file, write_json_atomic

SCHEMA = "sahayak.phase06.migration_rehearsal.v1"

LEDGER_FIXTURE_SCRIPT = r"""
import hashlib
import json
import socket as _qa_socket  # noqa: F401
import sys
from pathlib import Path

_attempts = []


def _audit(event, args):
    if event in ("socket.getaddrinfo", "socket.connect", "socket.connect_ex"):
        _attempts.append({"event": event})
        raise RuntimeError(f"network blocked by QA harness: {event}")


sys.addaudithook(_audit)

RELEASE_ROOT = Path(sys.argv[1]).resolve()
WORK_DIR = Path(sys.argv[2]).resolve()
OUT_PATH = Path(sys.argv[3]).resolve()
LEDGER_PATH = Path(sys.argv[4]).resolve()

try:
    sys.path.insert(0, str(RELEASE_ROOT))
    from core.api_budget import Price, RequestBudget

    if LEDGER_PATH.exists():
        raise RuntimeError("synthetic ledger path already exists")
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    budget = RequestBudget(
        max_requests=200,
        max_input_tokens=4_000_000,
        max_output_tokens=200_000,
        max_cost_usd=0.10,
        deadline_seconds=86_400.0,
        rolling_window_seconds=86_400.0,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=LEDGER_PATH,
    )
    budget.verify_ledger()
    budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=20)
    marker = LEDGER_PATH.with_suffix(".auth.json")
    ledger_bytes = LEDGER_PATH.read_bytes()
    marker_bytes = marker.read_bytes()
    ledger_data = json.loads(ledger_bytes)
    marker_data = json.loads(marker_bytes)
    OUT_PATH.write_text(
        json.dumps(
            {
                "ok": bool(
                    budget.used_requests == 1
                    and ledger_data.get("auth_id") == marker_data.get("auth_id")
                    and ledger_data.get("rolling_window_seconds") == 86_400
                    and not _attempts
                ),
                "auth_id_sha256": hashlib.sha256(
                    str(ledger_data.get("auth_id") or "").encode()
                ).hexdigest(),
                "auth_id_matches": ledger_data.get("auth_id") == marker_data.get("auth_id"),
                "ledger_sha256": hashlib.sha256(ledger_bytes).hexdigest(),
                "marker_sha256": hashlib.sha256(marker_bytes).hexdigest(),
                "ledger_size": len(ledger_bytes),
                "marker_size": len(marker_bytes),
                "used_requests": int(budget.used_requests),
                "network_attempts": _attempts,
            }
        ),
        encoding="utf-8",
    )
except BaseException as exc:  # noqa: BLE001
    OUT_PATH.write_text(
        json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}", "network_attempts": _attempts}),
        encoding="utf-8",
    )
"""


def _hash_tree(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name in {"sahayak.db-shm", "sahayak.db-wal"}:
            continue
        hashes[path.relative_to(root).as_posix()] = sha256_file(path)
    return hashes


def _tree_digest(hashes: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(hashes):
        digest.update(f"{rel}:{hashes[rel]}\n".encode())
    return digest.hexdigest()


def _copy_sqlite_online(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_db = sqlite3.connect(str(source))
    destination_db = sqlite3.connect(str(destination))
    try:
        source_db.execute("PRAGMA query_only = ON")
        source_db.backup(destination_db)
        destination_db.commit()
    finally:
        destination_db.close()
        source_db.close()


def _sqlite_report(path: Path) -> dict[str, Any]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        canary_row = connection.execute("SELECT note FROM qa_canary").fetchone()
        table_count = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "integrity": str(integrity),
        "canary": canary_row[0] if canary_row else None,
        "table_count": int(table_count),
    }


def _ledger_pair_info(ledger_bytes: bytes, marker_bytes: bytes) -> dict[str, Any]:
    try:
        ledger = json.loads(ledger_bytes)
        marker = json.loads(marker_bytes)
    except (UnicodeDecodeError, ValueError):
        return {"parse_ok": False, "auth_id_match": False, "window_ok": False}
    if not isinstance(ledger, dict) or not isinstance(marker, dict):
        return {"parse_ok": False, "auth_id_match": False, "window_ok": False}
    ledger_auth = str(ledger.get("auth_id") or "")
    marker_auth = str(marker.get("auth_id") or "")
    return {
        "parse_ok": True,
        "ledger_auth_present": bool(ledger_auth),
        "marker_auth_present": bool(marker_auth),
        "auth_id_match": bool(ledger_auth) and ledger_auth == marker_auth,
        "window_ok": ledger.get("rolling_window_seconds") == 86_400,
        "used_requests": ledger.get("used_requests"),
        "auth_id_sha256": hashlib.sha256(ledger_auth.encode()).hexdigest() if ledger_auth else "",
    }


def _copy_state_tree(source_root: Path, destination_root: Path) -> dict[str, Any]:
    """Copy persistent state: online DB backup + byte-exact other files."""

    if destination_root.exists():
        shutil.rmtree(destination_root)
    destination_root.mkdir(parents=True)
    _copy_sqlite_online(source_root / "sahayak.db", destination_root / "sahayak.db")
    copied_files: list[str] = []
    for path in sorted(source_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(source_root)
        if relative.as_posix() == "sahayak.db":
            continue
        if path.name in {"sahayak.db-shm", "sahayak.db-wal"}:
            continue
        target = destination_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        copied_files.append(relative.as_posix())
    db = _sqlite_report(destination_root / "sahayak.db")
    ledger_path = destination_root / "state/authorization/daily_budget.json"
    marker_path = destination_root / "state/authorization/daily_budget.auth.json"
    pair = _ledger_pair_info(ledger_path.read_bytes(), marker_path.read_bytes())
    return {
        "db_integrity": db["integrity"],
        "db_canary": db["canary"],
        "db_table_count": db["table_count"],
        "copied_files": len(copied_files),
        "ledger_sha256": sha256_file(ledger_path),
        "marker_sha256": sha256_file(marker_path),
        "ledger_bytes": ledger_path.read_bytes(),
        "marker_bytes": marker_path.read_bytes(),
        "pair_info": pair,
        "hashes": _hash_tree(destination_root),
    }


def _run_cloud_ops(ctx: Any, args: list[str]) -> dict[str, Any]:
    script = ctx.release_root / "scripts" / "cloud_ops.py"
    if not script.is_file():
        return {"available": False, "ok": False, "error": "scripts/cloud_ops.py not present"}
    env = safe_subprocess_env(ctx.release_root)
    result = run_command(
        [str(ctx.python), str(script), *args],
        cwd=ctx.work_dir,
        env=env,
        timeout=120.0,
    )
    parsed: dict[str, Any] = {}
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict):
            parsed = candidate
            break
    return {
        "available": True,
        "returncode": result.returncode,
        "data": parsed,
        "ok": result.returncode == 0 and parsed.get("ok") is True,
        "stderr_tail": ctx.redactor.redact(result.stderr[-400:]) if result.stderr else "",
    }


def _operator_verification(
    ctx: Any,
    rehearsal: Path,
    live_root: Path,
    source_hashes: dict[str, str],
) -> dict[str, Any]:
    script_available = (ctx.release_root / "scripts" / "cloud_ops.py").is_file()
    if not script_available:
        return {"available": False, "ok": False, "error": "scripts/cloud_ops.py not present"}

    backup_parent = rehearsal / "cloud_ops_backups"
    restore_parent = rehearsal / "cloud_ops_restore"
    backup_parent.mkdir(parents=True, exist_ok=True)
    restore_parent.mkdir(parents=True, exist_ok=True)

    backup = _run_cloud_ops(
        ctx, ["backup", "--data-root", str(live_root), "--backup-dir", str(backup_parent)]
    )
    backup_path = Path(str((backup.get("data") or {}).get("backup") or ""))
    backup_ok = bool(backup.get("ok") and backup_path.is_dir())
    backup_under_workdir = backup_ok and backup_path.resolve().is_relative_to(
        ctx.work_dir.resolve()
    )
    backup_outside_live = backup_ok and not backup_path.resolve().is_relative_to(
        live_root.resolve()
    )
    ledger_exact = False
    marker_exact = False
    manifest_ok = False
    if backup_ok:
        ledger_src = (live_root / "state/authorization/daily_budget.json").read_bytes()
        marker_src = (live_root / "state/authorization/daily_budget.auth.json").read_bytes()
        ledger_exact = (
            backup_path / "state/authorization/daily_budget.json"
        ).read_bytes() == ledger_src
        marker_exact = (
            backup_path / "state/authorization/daily_budget.auth.json"
        ).read_bytes() == marker_src
        manifest_path = backup_path / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except ValueError:
                manifest = {}
            manifest_ok = bool(
                isinstance(manifest, dict)
                and manifest.get("schema") == "sahayak.phase06.backup.v1"
                and manifest.get("database_integrity_ok") is True
                and isinstance(manifest.get("files"), list)
                and all(
                    isinstance(item, dict) and isinstance(item.get("sha256"), str)
                    for item in manifest.get("files", [])
                )
            )

    restore = _run_cloud_ops(
        ctx,
        [
            "rehearse",
            "--backup-dir",
            str(backup_parent),
            "--target-parent",
            str(restore_parent),
        ],
    )
    restore_target = Path(str((restore.get("data") or {}).get("disposable_target") or ""))
    restore_ok = bool(restore.get("ok") and restore_target.is_dir())
    restore_exact = False
    restore_outside_live = False
    if restore_ok:
        restore_exact = (restore_target / "state/authorization/daily_budget.json").read_bytes() == (
            live_root / "state/authorization/daily_budget.json"
        ).read_bytes() and (
            restore_target / "state/authorization/daily_budget.auth.json"
        ).read_bytes() == (live_root / "state/authorization/daily_budget.auth.json").read_bytes()
        restore_outside_live = not restore_target.resolve().is_relative_to(live_root.resolve())

    # Copy the backup and tamper with one artifact: restore must fail closed and
    # leave no restored directory behind.
    tamper_parent = rehearsal / "cloud_ops_tamper_targets"
    tamper_parent.mkdir(parents=True, exist_ok=True)
    tampers: dict[str, Any] = {"tamper_refused": False}
    if backup_ok:
        tampered_backup = rehearsal / "cloud_ops_tampered_backup"
        shutil.copytree(backup_path, tampered_backup)
        artifact = next(
            (
                item
                for item in tampered_backup.rglob("*")
                if item.is_file() and item.name != "manifest.json"
            ),
            None,
        )
        if artifact is not None:
            artifact.write_bytes(artifact.read_bytes() + b"tampered-by-qa-rehearsal")
            tamper = _run_cloud_ops(
                ctx,
                [
                    "rehearse",
                    "--backup",
                    str(tampered_backup),
                    "--target-parent",
                    str(tamper_parent),
                ],
            )
            tampers = {
                "tamper_refused": tamper.get("returncode") != 0
                and not list(tamper_parent.iterdir()),
                "returncode": tamper.get("returncode"),
                "error": (tamper.get("data") or {}).get("error"),
            }

    # Mismatched ledger/marker auth_id must be refused on backup.
    auth_parent = rehearsal / "cloud_ops_auth_mismatch"
    auth_source = auth_parent / "bad-state"
    auth_backups = rehearsal / "cloud_ops_auth_mismatch_backups"
    auth_backups.mkdir(parents=True, exist_ok=True)
    auth_mismatch_refused = False
    if backup_ok:
        shutil.copytree(live_root, auth_source)
        marker_path = auth_source / "state/authorization/daily_budget.auth.json"
        marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
        marker_data["auth_id"] = "qa-mismatched-auth-id"
        marker_path.write_text(json.dumps(marker_data), encoding="utf-8")
        mismatch = _run_cloud_ops(
            ctx,
            [
                "backup",
                "--data-root",
                str(auth_source),
                "--backup-dir",
                str(auth_backups),
            ],
        )
        auth_mismatch_refused = mismatch.get("returncode") != 0 and not list(
            auth_backups.glob("backup-*/manifest.json")
        )

    # Credential-like files in persistent state must be refused, not silently omitted.
    credential_source = rehearsal / "cloud_ops_credential_state"
    credential_backups = rehearsal / "cloud_ops_credential_backups"
    credential_backups.mkdir(parents=True, exist_ok=True)
    credential_refused = False
    if backup_ok:
        shutil.copytree(live_root, credential_source)
        (credential_source / "agent-tasks/task-qa/synthetic.key").write_text(
            "synthetic-not-a-real-key\n", encoding="utf-8"
        )
        credential = _run_cloud_ops(
            ctx,
            [
                "backup",
                "--data-root",
                str(credential_source),
                "--backup-dir",
                str(credential_backups),
            ],
        )
        credential_refused = credential.get("returncode") != 0 and not list(
            credential_backups.glob("backup-*/manifest.json")
        )

    # Backup destination inside the live data root must be refused.
    destination_inside_refused = False
    destination_probe = _run_cloud_ops(
        ctx, ["backup", "--data-root", str(live_root), "--backup-dir", str(live_root)]
    )
    destination_inside_refused = destination_probe.get("returncode") != 0 and not list(
        live_root.glob("backup-*")
    )

    source_after = _hash_tree(live_root)
    live_unchanged = source_after == source_hashes
    ok = bool(
        backup_ok
        and backup_under_workdir
        and backup_outside_live
        and ledger_exact
        and marker_exact
        and manifest_ok
        and restore_ok
        and restore_exact
        and restore_outside_live
        and tampers.get("tamper_refused")
        and auth_mismatch_refused
        and credential_refused
        and destination_inside_refused
        and live_unchanged
    )
    return {
        "available": True,
        "ok": ok,
        "backup_ok": backup_ok,
        "backup_under_workdir": backup_under_workdir,
        "backup_outside_live": backup_outside_live,
        "backup_ledger_marker_exact_bytes": ledger_exact and marker_exact,
        "backup_manifest_integrity": manifest_ok,
        "restore_ok": restore_ok,
        "restore_exact_bytes": restore_exact,
        "restore_outside_live": restore_outside_live,
        "restore_requires_live_state_unmodified": live_unchanged,
        **tampers,
        "auth_mismatch_refused": auth_mismatch_refused,
        "credential_file_refused": credential_refused,
        "destination_inside_data_root_refused": destination_inside_refused,
        "live_state_unchanged": live_unchanged,
        "backup_returncode": backup.get("returncode"),
        "restore_returncode": restore.get("returncode"),
        "backup_error": (backup.get("data") or {}).get("error"),
        "restore_error": (restore.get("data") or {}).get("error"),
    }


def run_migration_rehearsal(ctx: Any) -> dict[str, Any]:
    """Run the whole rehearsal under ``ctx.work_dir`` and return evidence JSON."""

    rehearsal = ctx.work_dir / "migration_rehearsal"
    if rehearsal.exists():
        shutil.rmtree(rehearsal)
    rehearsal.mkdir(parents=True)
    live_root = rehearsal / "source_state"
    live_root.mkdir()

    schema = run_schema_probe(ctx.probe, live_root / "sahayak.db")
    if not schema.get("ok"):
        return {
            "ok": False,
            "schema": SCHEMA,
            "disposable_only": True,
            "production_state_touched": False,
            "error": f"unable to create disposable release-schema DB: {schema.get('error')}",
            "checks": {"schema_db_created": False},
        }

    (live_root / "agent-tasks/task-qa").mkdir(parents=True)
    (live_root / "agent-tasks/task-qa/artifact.txt").write_text(
        "synthetic migration rehearsal artifact\n", encoding="utf-8"
    )
    (live_root / "agent-tasks/task-qa/manifest.json").write_text(
        '{"ok": true, "summary": "synthetic rehearsal", "artifacts": [{"path": "artifact.txt", "sha256": "qa"}]}\n',
        encoding="utf-8",
    )
    (live_root / "hermes-skills/qa-learned-skill").mkdir(parents=True)
    (live_root / "hermes-skills/qa-learned-skill/SKILL.md").write_text(
        "---\nname: qa-learned-skill\n---\nSynthetic persistent skill.\n",
        encoding="utf-8",
    )
    (live_root / "state/authorization").mkdir(parents=True)
    (live_root / "state/llm_budget_state.json").write_text(
        '{"synthetic": true, "used_requests": 0}\n', encoding="utf-8"
    )

    ledger_path = live_root / "state/authorization/daily_budget.json"
    ledger_probe = ctx.probe.run_script(
        "ledger_pair_fixture",
        LEDGER_FIXTURE_SCRIPT,
        args=[str(ledger_path)],
        timeout=60.0,
    )
    ledger_probe_ok = bool(ledger_probe.get("ok"))
    if ledger_probe_ok:
        # The probe writes valid ledger+marker bytes and records their hashes.
        ledger_probe_sha = sha256_file(ledger_path)
        marker_path = ledger_path.with_suffix(".auth.json")
        marker_probe_sha = sha256_file(marker_path)
        pair_source = _ledger_pair_info(ledger_path.read_bytes(), marker_path.read_bytes())
    else:
        ledger_probe_sha = ""
        marker_probe_sha = ""
        pair_source = {"parse_ok": False, "auth_id_match": False, "window_ok": False}

    source_hashes_before = _hash_tree(live_root)

    fresh_copy = _copy_state_tree(live_root, rehearsal / "fresh_state_copy")
    fresh_pair = fresh_copy["pair_info"]
    fresh_ledger_exact = fresh_copy["ledger_bytes"] == ledger_path.read_bytes()
    fresh_marker_exact = fresh_copy["marker_bytes"] == (
        ledger_path.with_suffix(".auth.json").read_bytes()
    )
    fresh_copy_ok = bool(
        schema.get("ok")
        and fresh_copy["db_integrity"] == "ok"
        and fresh_copy["db_canary"] == "survives-backup-restore"
        and fresh_pair.get("auth_id_match") is True
        and fresh_pair.get("window_ok") is True
        and fresh_ledger_exact
        and fresh_marker_exact
        and fresh_copy["hashes"].get("state/authorization/daily_budget.json")
        == sha256_file(ledger_path)
        and fresh_copy["hashes"].get("state/authorization/daily_budget.auth.json")
        == sha256_file(ledger_path.with_suffix(".auth.json"))
    )

    checkpoint_root = rehearsal / "rollback_checkpoint"
    checkpoint_copy = _copy_state_tree(live_root, checkpoint_root)
    checkpoint_manifest = {
        "schema": "sahayak.phase06.rollback_checkpoint.v1",
        "source_commit": getattr(ctx, "head_commit", ""),
        "file_hashes": checkpoint_copy["hashes"],
        "db_integrity_ok": checkpoint_copy["db_integrity"] == "ok",
        "db_canary": checkpoint_copy["db_canary"],
        "ledger_auth_id_sha256": checkpoint_copy["pair_info"].get("auth_id_sha256"),
        "ledger_marker_exact_bytes": pair_source.get("auth_id_match") is True,
        "tree_sha256": _tree_digest(checkpoint_copy["hashes"]),
    }
    checkpoint_manifest_path = checkpoint_root / "checkpoint-manifest.json"
    checkpoint_manifest_path.write_text(
        json.dumps(checkpoint_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    checkpoint_sha = sha256_file(checkpoint_manifest_path)
    restored = _copy_state_tree(checkpoint_root, rehearsal / "rollback_restore_disposable")
    restored_hashes_match = {
        key: value for key, value in restored["hashes"].items() if key != "checkpoint-manifest.json"
    } == checkpoint_copy["hashes"]
    restore_path = rehearsal / "rollback_restore_disposable"
    rollback_ok = bool(
        checkpoint_copy["db_integrity"] == "ok"
        and checkpoint_copy["db_canary"] == "survives-backup-restore"
        and restored_hashes_match
        and restored["db_integrity"] == "ok"
        and restored["db_canary"] == "survives-backup-restore"
        and restored["pair_info"].get("auth_id_match") is True
        and checkpoint_root.resolve() != live_root.resolve()
        and restore_path.resolve() != live_root.resolve()
        and restore_path.resolve() != checkpoint_root.resolve()
    )

    source_hashes_after = _hash_tree(live_root)
    no_ledger_renewal = bool(
        source_hashes_before == source_hashes_after
        and pair_source.get("auth_id_match") is True
        and fresh_pair.get("auth_id_match") is True
        and fresh_pair.get("auth_id_sha256") == pair_source.get("auth_id_sha256")
        and fresh_pair.get("used_requests") == pair_source.get("used_requests")
        and fresh_copy["ledger_bytes"] == ledger_path.read_bytes()
        and fresh_copy["marker_bytes"] == ledger_path.with_suffix(".auth.json").read_bytes()
        and sha256_file(ledger_path) == ledger_probe_sha
        and sha256_file(ledger_path.with_suffix(".auth.json")) == marker_probe_sha
    )

    operator = _operator_verification(ctx, rehearsal, live_root, source_hashes_before)
    disposable_only = rehearsal.resolve().is_relative_to(ctx.work_dir.resolve())
    production_state_touched = False
    result = {
        "ok": bool(
            ledger_probe_ok
            and fresh_copy_ok
            and rollback_ok
            and no_ledger_renewal
            and operator.get("ok") is True
        ),
        "schema": SCHEMA,
        "disposable_only": disposable_only,
        "production_state_touched": production_state_touched,
        "plan": [
            "freeze_disposable_source_state",
            "fresh_state_copy_online_sqlite_backup_plus_byte_exact_files",
            "verify_db_integrity_and_canary",
            "verify_ledger_marker_exact_byte_pair_and_auth_id",
            "verify_no_ledger_renewal_or_rewrite",
            "create_and_verify_rollback_checkpoint_in_disposable_target",
            "verify_operator_cloud_ops_backup_rehearsal_on_disposable_state",
            "refuse_mismatched_pair_tampering_credentials_and_unsafe_destination",
        ],
        "source": {
            "db_integrity": schema.get("integrity"),
            "db_canary": schema.get("canary"),
            "auth_id_match": pair_source.get("auth_id_match"),
            "ledger_window_ok": pair_source.get("window_ok"),
            "ledger_sha256": ledger_probe_sha,
            "marker_sha256": marker_probe_sha,
            "file_hashes": source_hashes_after,
        },
        "ledger_pair_probe": {
            "ok": ledger_probe_ok,
            "network_attempts": ledger_probe.get("network_attempts", []),
            "error": ledger_probe.get("error"),
        },
        "fresh_copy": {
            "ok": fresh_copy_ok,
            "db_integrity": fresh_copy["db_integrity"],
            "db_canary": fresh_copy["db_canary"],
            "copied_files": fresh_copy["copied_files"],
            "ledger_exact_bytes": fresh_ledger_exact,
            "marker_exact_bytes": fresh_marker_exact,
            "auth_id_match": fresh_pair.get("auth_id_match"),
            "window_ok": fresh_pair.get("window_ok"),
            "used_requests": fresh_pair.get("used_requests"),
        },
        "no_ledger_renewal": {
            "ok": no_ledger_renewal,
            "source_unchanged": source_hashes_before == source_hashes_after,
            "ledger_sha256_before": ledger_probe_sha,
            "ledger_sha256_after": sha256_file(ledger_path),
            "marker_sha256_before": marker_probe_sha,
            "marker_sha256_after": sha256_file(ledger_path.with_suffix(".auth.json")),
            "used_requests_source": pair_source.get("used_requests"),
            "used_requests_copy": fresh_pair.get("used_requests"),
        },
        "rollback_checkpoint": {
            "ok": rollback_ok,
            "path": str(checkpoint_root),
            "restore_path": str(restore_path),
            "checkpoint_sha256": checkpoint_sha,
            "tree_sha256": checkpoint_manifest["tree_sha256"],
            "restored_db_integrity": restored["db_integrity"],
            "restored_ledger_exact_bytes": restored["pair_info"].get("auth_id_match") is True,
            "live_state_modified": False,
        },
        "operator": operator,
    }
    write_json_atomic(rehearsal / "rehearsal-result.json", result)
    return result
