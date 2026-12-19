#!/usr/bin/env python3
"""Phase 6 local acceptance harness.

Usage:
    python deploy/cloud/qa/run_local_acceptance.py \
        --release-root <release root> \
        --work-dir <new empty work directory> \
        [--python <Python 3.12 interpreter with project deps>] \
        [--accepted-ref <tag-or-commit>] \
        [--evidence-dir <dir with optional per-gate cloud evidence JSON>] \
        [--inference-evidence <cloud inference evidence JSON>] \
        [--only-gates id1,id2]

Exit codes:
    0  all executed local/evidence gates PASS (cloud-only gates with no
       evidence remain explicit UNTESTED and are reported; deployment readiness
       is then UNTESTED)
    2  at least one executed gate FAIL
    3  invalid invocation / unsafe path / harness error
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dynamic_probes import ProbeContext, python_has_project_deps  # noqa: E402
from qa_common import (  # noqa: E402
    QA_SCHEMA,
    Redactor,
    build_index,
    make_check,
    make_result,
    python_info,
    run_command,
    safe_subprocess_env,
    validate_paths,
    write_json_atomic,
)
from static_gates import GATE_BUILDERS, GateContext  # noqa: E402

TOOL = {"name": "sahayak-phase06-local-acceptance", "version": "1.0.0"}
GATE_LABELS = {
    "source_identity": "Accepted source identity",
    "release_hygiene": "Release hygiene / no secrets",
    "runtime_topology": "SQLite + InlineQueue + polling topology",
    "persistent_paths": "Persistent stores and paths",
    "restart_recovery_units": "Automatic restart/recovery units",
    "backup_rollback_rehearsal": "Backup + disposable rollback rehearsal",
    "hermes_worker_isolation": "Rootless Hermes worker isolation",
    "r2_optional": "Optional R2 disabled by default",
    "scheduler_durability": "Scheduler durability",
    "claim_based_outbox": "Claim-based outbox",
    "rolling_daily_budget": "Rolling daily budget retained",
    "e2e_telegram_fake_transports": "E2E Telegram response + task artifact (fake transports)",
    "optional_integrations": "Optional integrations (Beacon/R2/Cloudflare), no mandatory Ollama",
    "migration_cutover": "Migration/cutover rehearsal + laptop-off evidence",
    "cloud_inference_real": "Real cloud inference (Token Harbor normal chat/Hermes)",
    "cloud_compute_deployment": "Cloud compute deployment evidence",
    "telegram_lifecycle": "Telegram lifecycle on cloud",
    "artifact_delivery": "Artifact delivery to Telegram",
    "website_publishing": "Website publishing evidence",
    "scheduled_tasks": "Scheduled tasks end-to-end",
    "memory_skills_restart_persistence": "Memory/skills restart persistence",
    "backups_security": "Cloud backups and security",
    "automatic_recovery": "Automatic recovery on cloud",
    "linux_single_instance_lock_probe": "Linux lock contention/crash probe",
}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sahayak Phase 6 local acceptance harness (disposable, no real network)."
    )
    parser.add_argument("--release-root", required=True, help="Release/worktree root to inspect")
    parser.add_argument(
        "--work-dir", required=True, help="New empty directory for outputs/probes/probe DBs"
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python 3.12 interpreter containing accepted project dependencies",
    )
    parser.add_argument(
        "--accepted-ref",
        default=None,
        help=(
            "Accepted source tag or commit SHA (default: sahayak-v2-phase05-accepted for "
            "the Phase 5 base; pass the accepted Phase 6 tag/commit for integrated runs)"
        ),
    )
    parser.add_argument(
        "--evidence-dir",
        default=None,
        help=(
            "Optional directory containing per-gate cloud evidence JSON files "
            "(cloud_inference.json, cloud_compute.json, telegram_lifecycle.json, "
            "artifact_delivery.json, website_publishing.json, scheduled_tasks.json, "
            "memory_skills_persistence.json, backups_security.json, automatic_recovery.json, "
            "cutover.json). Missing files leave those gates explicit UNTESTED."
        ),
    )
    parser.add_argument(
        "--inference-evidence",
        default=None,
        help="Optional JSON evidence file for the real cloud inference gate",
    )
    parser.add_argument(
        "--vps-evidence",
        default=None,
        help=(
            "Deprecated alias for --inference-evidence; the old VPS/Ollama-only evidence "
            "schema is no longer accepted"
        ),
    )
    parser.add_argument(
        "--only-gates",
        default=None,
        help="Comma-separated gate ids for focused runs (diagnostics; deployment readiness becomes PARTIAL)",
    )
    return parser.parse_args(argv)


def _error_exit(message: str) -> int:
    print(f"ERROR: {message}", file=sys.stderr)
    return 3


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    redactor = Redactor()

    try:
        release_root, work_dir = validate_paths(Path(args.release_root), Path(args.work_dir))
    except (ValueError, OSError) as exc:
        return _error_exit(redactor.redact(str(exc)))

    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        if any(work_dir.iterdir()):
            raise ValueError("--work-dir must be empty")
    except (ValueError, OSError) as exc:
        return _error_exit(redactor.redact(str(exc)))

    python = Path(args.python).expanduser()
    if not python.is_absolute():
        python = (Path.cwd() / python).resolve()
    try:
        python = python.resolve(strict=True)
        if not python.is_file():
            raise ValueError("interpreter is not a file")
    except (ValueError, OSError) as exc:
        return _error_exit(f"--python is not a valid interpreter: {redactor.redact(str(exc))}")

    evidence_dir: Path | None = None
    if args.evidence_dir:
        candidate_dir = Path(args.evidence_dir).expanduser()
        if not candidate_dir.is_absolute():
            candidate_dir = (Path.cwd() / candidate_dir).resolve(strict=False)
        else:
            candidate_dir = candidate_dir.resolve(strict=False)
        if not candidate_dir.is_dir():
            return _error_exit(
                f"--evidence-dir is not a directory: {redactor.redact(str(candidate_dir))}"
            )
        evidence_dir = candidate_dir

    inference_raw = args.inference_evidence or args.vps_evidence
    inference_path: Path | None = None
    if inference_raw:
        inference_path = Path(inference_raw).expanduser()
        if not inference_path.is_absolute():
            inference_path = (Path.cwd() / inference_path).resolve()
        else:
            inference_path = inference_path.resolve(strict=False)

    index = build_index(release_root)
    git_env = safe_subprocess_env(release_root)
    head_result = run_command(
        ["git", "-C", str(release_root), "rev-parse", "HEAD"],
        cwd=work_dir,
        env=git_env,
        timeout=30.0,
    )
    head_commit = head_result.stdout.strip() if head_result.returncode == 0 else ""
    deps_ok, deps_detail = python_has_project_deps(python)
    probe_ctx = ProbeContext(
        release_root=release_root,
        work_dir=work_dir,
        python=python,
        redactor=redactor,
    )
    ctx = GateContext(
        release_root=release_root,
        work_dir=work_dir,
        index=index,
        python=python,
        accepted_ref=args.accepted_ref,
        evidence_dir=evidence_dir,
        inference_evidence=inference_path,
        head_commit=head_commit,
        redactor=redactor,
        probe=probe_ctx,
    )

    selected: set[str] | None = None
    if args.only_gates:
        selected = {item.strip() for item in args.only_gates.split(",") if item.strip()}
    builders = []
    for builder in GATE_BUILDERS:
        gate_id = _gate_id_for_builder(builder)
        if selected is None or gate_id in selected:
            builders.append((gate_id, builder))
    if selected is not None:
        unknown = sorted(selected - {gate_id for gate_id, _ in builders})
        if unknown:
            return _error_exit(f"unknown gate id(s): {', '.join(unknown)}")

    gates: list[dict[str, Any]] = []
    for gate_id, builder in builders:
        try:
            result = builder(ctx)
        except Exception as exc:
            result = make_result(
                gate_id,
                GATE_LABELS.get(gate_id, gate_id),
                "static",
                [make_check("gate_execution", False, f"{type(exc).__name__}: {exc}")],
            )
        result = redactor.redact_obj(result)
        gates.append(result)

    passed = [g for g in gates if g["status"] == "PASS"]
    failed = [g for g in gates if g["status"] == "FAIL"]
    untested = [g for g in gates if g["status"] == "UNTESTED"]
    required_untested = [g["id"] for g in untested if g.get("required_for_deployment", True)]
    local_status = "PASS" if not failed else "FAIL"
    if selected is not None:
        deployment_readiness = "FAIL" if failed else "PARTIAL"
    elif failed:
        deployment_readiness = "FAIL"
    elif required_untested:
        deployment_readiness = "UNTESTED"
    else:
        deployment_readiness = "PASS"

    generated_at = _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat()
    payload = {
        "schema": QA_SCHEMA,
        "generated_at": generated_at,
        "tool": TOOL,
        "inputs": {
            "release_root": str(release_root),
            "work_dir": str(work_dir),
            "python": python_info(python),
            "python_project_dependencies_available": deps_ok,
            "python_project_dependencies_detail": redactor.redact(deps_detail),
            "accepted_ref": args.accepted_ref or "sahayak-v2-phase05-accepted (default)",
            "head_commit": head_commit or None,
            "evidence_dir": str(evidence_dir) if evidence_dir else None,
            "inference_evidence": str(inference_path) if inference_path else None,
            "selected_gates": sorted(selected) if selected else "all",
        },
        "overall": {
            "local_status": local_status,
            "deployment_readiness": deployment_readiness,
            "passed": len(passed),
            "failed": len(failed),
            "untested": len(untested),
            "total": len(gates),
            "failed_gates": [g["id"] for g in failed],
            "untested_gates": [g["id"] for g in untested],
            "required_untested_gates": required_untested,
        },
        "gates": gates,
        "redaction": {"hits": redactor.hits},
    }

    result_path = work_dir / "acceptance-results.json"
    try:
        write_json_atomic(result_path, payload)
    except OSError as exc:
        return _error_exit(f"could not write results JSON: {redactor.redact(str(exc))}")

    print(f"Sahayak Phase 6 local acceptance — {generated_at}")
    print(f"release_root={release_root}")
    print(f"work_dir={work_dir}")
    print(
        f"python={python} (project deps: {'OK' if deps_ok else 'MISSING: ' + redactor.redact(deps_detail)})"
    )
    print("")
    for gate in gates:
        print(f"[{gate['status']:8}] {gate['id']}: {gate['title']}")
        for check in gate["checks"]:
            if check["status"] != "PASS":
                print(
                    f"           - {check['status']}: {check['name']} — {redactor.redact(check.get('detail', ''))}"
                )
    print("")
    print(
        f"LOCAL_ACCEPTANCE={local_status} DEPLOYMENT_READINESS={deployment_readiness} "
        f"passed={len(passed)} failed={len(failed)} untested={len(untested)} total={len(gates)}"
    )
    if required_untested:
        print(f"required_untested_gates={','.join(required_untested)}")
    print(f"results={result_path}")
    print(f"redaction_hits={redactor.hits}")
    _ = json
    return 0 if not failed else 2


def _gate_id_for_builder(builder: Any) -> str:
    mapping = {
        "gate_source_identity": "source_identity",
        "gate_release_hygiene": "release_hygiene",
        "gate_runtime_topology": "runtime_topology",
        "gate_persistent_paths": "persistent_paths",
        "gate_restart_units": "restart_recovery_units",
        "gate_backup_rollback": "backup_rollback_rehearsal",
        "gate_hermes_worker": "hermes_worker_isolation",
        "gate_r2_optional": "r2_optional",
        "gate_scheduler_durability": "scheduler_durability",
        "gate_outbox_claim": "claim_based_outbox",
        "gate_rolling_budget": "rolling_daily_budget",
        "gate_e2e": "e2e_telegram_fake_transports",
        "gate_optional_integrations": "optional_integrations",
        "gate_migration_cutover": "migration_cutover",
        "gate_cloud_inference": "cloud_inference_real",
        "gate_cloud_compute_deployment": "cloud_compute_deployment",
        "gate_telegram_lifecycle": "telegram_lifecycle",
        "gate_artifact_delivery": "artifact_delivery",
        "gate_website_publishing": "website_publishing",
        "gate_scheduled_tasks": "scheduled_tasks",
        "gate_memory_skills_persistence": "memory_skills_restart_persistence",
        "gate_backups_security": "backups_security",
        "gate_automatic_recovery": "automatic_recovery",
        "gate_linux_lock_probe": "linux_single_instance_lock_probe",
    }
    return mapping[getattr(builder, "__name__", "")]


if __name__ == "__main__":
    raise SystemExit(main())
