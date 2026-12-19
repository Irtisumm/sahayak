"""Self-tests for the Phase 6 local acceptance harness.

Uses synthetic disposable fixtures under pytest temp directories only. No real
Telegram/provider/R2 traffic, no production paths, no environment/ledger reads.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "deploy" / "cloud" / "qa" / "run_local_acceptance.py"
QA_DIR = REPO_ROOT / "deploy" / "cloud" / "qa"
if str(QA_DIR) not in sys.path:
    sys.path.insert(0, str(QA_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import qa_common  # type: ignore[import-not-found]  # noqa: E402
from fixture_builder import build_fixture  # type: ignore[import-not-found]  # noqa: E402

LOCAL_PASS_GATES = {
    "source_identity",
    "release_hygiene",
    "runtime_topology",
    "persistent_paths",
    "restart_recovery_units",
    "backup_rollback_rehearsal",
    "hermes_worker_isolation",
    "r2_optional",
    "scheduler_durability",
    "claim_based_outbox",
    "rolling_daily_budget",
    "e2e_telegram_fake_transports",
    "optional_integrations",
}

CLOUD_ONLY_UNTESTED_GATES = {
    "cloud_inference_real",
    "cloud_compute_deployment",
    "telegram_lifecycle",
    "artifact_delivery",
    "website_publishing",
    "scheduled_tasks",
    "memory_skills_restart_persistence",
    "backups_security",
    "automatic_recovery",
    "migration_cutover",
}


def _git_env(base: Path) -> dict[str, str]:
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(base),
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "COMSPEC": os.environ.get("COMSPEC", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
    }


def _head_commit(release: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(release), "rev-parse", "HEAD"],
        env=_git_env(release.parent),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _cloud_inference_evidence(head: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": "sahayak.phase06.cloud_inference.v1",
        "environment": "cloud",
        "source_commit": head,
        "executed_at": "2026-12-15T10:00:00Z",
        "paths": ["normal_chat", "hermes_real_inference"],
        "real_inference": True,
        "fake_llm_used": False,
        "deterministic_fallback_used": False,
        "provider": "tokenharbor",
        "model": "qwen3.7-flash",
        "model_evidence": {
            "model_observed": "qwen3.7-flash",
            "source": "response_json",
            "response_id": "resp-qa-1",
        },
        "usage": {"input_tokens": 12, "output_tokens": 9},
        "local_ollama_used": False,
        "local_ollama_required": False,
        "reply_text": "আসসালামু আলাইকুম, আমি সাহায্য করতে পারি।",
        "request_id": "req-qa-1",
    }
    data.update(overrides)
    return data


@pytest.fixture(scope="session")
def valid_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("qa_valid")
    return Path(build_fixture(base / "release", overlays=True, git=True))


def _kill_tree(process: subprocess.Popen[str]) -> None:
    """Kill the harness process AND its descendants, then wait for the child.

    ``subprocess.run(timeout=...)`` kills only the direct child. On Windows the
    timeout kill then blocks forever in pipe cleanup whenever a grandchild
    (a gate probe) inherited stdout/stderr. Mirror ``core/hermes_adapter.py``:
    ``taskkill /F /T`` on Windows, process-group SIGKILL on POSIX.
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    else:
        import signal

        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", None)
        try:
            if getpgid is not None and killpg is not None and sigkill is not None:
                killpg(getpgid(process.pid), sigkill)
            else:
                process.kill()
        except OSError:
            process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _run_harness_process(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run the harness, killing the whole process tree on timeout.

    Returns a CompletedProcess either way, so a stalled harness surfaces as a
    fast assertion failure instead of an indefinite hang.
    """
    popen: subprocess.Popen[str] = subprocess.Popen(
        command,
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        # New process group / job so the timeout can kill the WHOLE tree.
        creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
        start_new_session=(os.name != "nt"),
    )
    try:
        stdout, stderr = popen.communicate(timeout=timeout)
        return subprocess.CompletedProcess(command, popen.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        _kill_tree(popen)
        stdout, stderr = popen.communicate(timeout=30)
        return subprocess.CompletedProcess(command, popen.returncode, stdout, stderr)


def run_harness(
    release_root: Path,
    work_dir: Path,
    *extra: str,
    timeout: int = 300,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    command = [
        sys.executable,
        str(HARNESS),
        "--release-root",
        str(release_root),
        "--work-dir",
        str(work_dir),
        "--python",
        sys.executable,
        *extra,
    ]
    completed = _run_harness_process(command, timeout)
    results_path = work_dir / "acceptance-results.json"
    assert results_path.is_file(), (
        f"no results JSON\nstdout={completed.stdout}\nstderr={completed.stderr}"
    )
    payload = json.loads(results_path.read_text(encoding="utf-8"))
    return completed, payload


def gates_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {gate["id"]: gate for gate in payload["gates"]}


def failed_check_names(gate: dict[str, Any]) -> set[str]:
    return {check["name"] for check in gate["checks"] if check["status"] == "FAIL"}


def copy_fixture(valid_fixture: Path, tmp_path: Path, name: str = "release") -> Path:
    dest = tmp_path / name
    shutil.copytree(valid_fixture, dest)
    return dest


def test_redaction_and_path_safety(tmp_path: Path) -> None:
    redactor = qa_common.Redactor()
    sample = (
        "TELEGRAM_BOT_TOKEN=123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi "
        "Authorization: Bearer abcdEFGH12345678 sk-QAONLYNOTAREALKEY1234567890 "
        "DAILY_TOKEN_BUDGET=2000000"
    )
    cleaned = redactor.redact(sample)
    assert "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi" not in cleaned
    assert "abcdEFGH12345678" not in cleaned
    assert "sk-QAONLYNOTAREALKEY1234567890" not in cleaned
    assert "DAILY_TOKEN_BUDGET=2000000" in cleaned
    assert redactor.hits >= 3

    assert qa_common.is_sensitive_path(".env")
    assert qa_common.is_sensitive_path("deploy/cloud/.env.production")
    assert qa_common.is_sensitive_path("deploy/cloud/bridge_token.txt")
    assert qa_common.is_sensitive_path("benchmarks/hermes/daily_budget.json")
    assert qa_common.is_sensitive_path("data/sahayak.db")
    assert not qa_common.is_sensitive_path(".env.example")
    assert not qa_common.is_sensitive_path("deploy/cloud/scripts/backup.py")

    release = tmp_path / "release"
    release.mkdir()
    (release / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (release / ".env").write_text("CANARY_SHOULD_NOT_BE_READ=xyz\n", encoding="utf-8")
    index = qa_common.build_index(release)
    with pytest.raises(ValueError, match="sensitive path"):
        index.read_text(".env")

    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "x").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="new and empty"):
        qa_common.validate_paths(release, nonempty)
    with pytest.raises(ValueError, match="outside --release-root"):
        qa_common.validate_paths(release, release / "nested-work")
    with pytest.raises(ValueError, match="must differ"):
        qa_common.validate_paths(release, release)


def test_valid_synthetic_fixture_passes_all_local_gates(
    valid_fixture: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    completed, payload = run_harness(
        valid_fixture, work, "--accepted-ref", "sahayak-v2-phase06-test"
    )
    gates = gates_by_id(payload)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert payload["schema"] == "sahayak.phase06.qa.v1"
    assert payload["overall"]["local_status"] == "PASS"
    assert payload["overall"]["failed"] == 0
    for gate_id in LOCAL_PASS_GATES:
        assert gates[gate_id]["status"] == "PASS", f"{gate_id}: {gates[gate_id]['checks']}"
    cloud_inference = gates["cloud_inference_real"]
    assert cloud_inference["status"] == "UNTESTED"
    assert "Token Harbor" in cloud_inference["detail"]
    assert "hermes_real_inference" in cloud_inference["detail"]
    assert "normal" in cloud_inference["detail"].lower()
    assert "not mandatory" in cloud_inference["detail"].lower()
    assert "FakeLLM" in cloud_inference["detail"]
    for gate_id in CLOUD_ONLY_UNTESTED_GATES - {"cloud_inference_real"}:
        assert gates[gate_id]["status"] == "UNTESTED", f"{gate_id}: {gates[gate_id]['checks']}"
        assert any(c["status"] == "UNTESTED" for c in gates[gate_id]["checks"])
    linux = gates["linux_single_instance_lock_probe"]
    if os.name != "posix":
        assert linux["status"] == "UNTESTED"
        assert "Coordinator-run" in linux["detail"]
        assert "systemd" in linux["detail"].lower()
    assert payload["overall"]["deployment_readiness"] in {"UNTESTED", "PASS"}
    if os.name != "posix":
        assert payload["overall"]["deployment_readiness"] == "UNTESTED"


def test_negative_missing_phase6_assets_detected_explicitly(tmp_path: Path) -> None:
    base_fixture = build_fixture(tmp_path / "base-release", overlays=False, git=False)
    # Make the missing-R2 condition independent of which Phase 6 files are
    # currently tracked: retain configuration, explicitly remove implementation.
    for relative in (
        "apps/cloud_artifacts.py",
        "core/cloud/s3_transport.py",
        "core/cloud/store.py",
        "core/cloud/task_archive.py",
    ):
        (base_fixture / relative).unlink(missing_ok=True)
    # Likewise, explicitly construct the missing durable scheduler condition.
    (base_fixture / "core/scheduler/engine.py").unlink(missing_ok=True)
    # The fixture copies git-tracked files only, so every deployment asset is
    # now present once a commit exists. Construct each remaining negative
    # condition explicitly instead of relying on untracked-file absence: the
    # release under test carries no deployment/storage configuration, no
    # restart units or Railway entrypoint, and no worker image definitions.
    shutil.rmtree(base_fixture / "deploy/cloud", ignore_errors=True)
    for relative in (
        "deploy/railway/entrypoint.sh",
        "railway.toml",
        "deploy/phase05-acceptance/Dockerfile.browser",
    ):
        (base_fixture / relative).unlink(missing_ok=True)
    work = tmp_path / "work"
    gate_list = (
        "persistent_paths,restart_recovery_units,backup_rollback_rehearsal,"
        "hermes_worker_isolation,r2_optional,scheduler_durability"
    )
    completed, payload = run_harness(base_fixture, work, "--only-gates", gate_list)
    gates = gates_by_id(payload)
    assert completed.returncode == 2
    for gate_id in gate_list.split(","):
        assert gates[gate_id]["status"] == "FAIL", gate_id
        assert gates[gate_id]["checks"], f"{gate_id} must report explicit checks"
        assert any(check["status"] == "FAIL" for check in gates[gate_id]["checks"])
    # Persistent-paths negativity is proven by the deterministic entrypoint
    # preflight probe: deploy/cloud texts include runtime sources, so file
    # removal alone cannot empty that scan.
    assert "railway_entrypoint_persistent_volume_and_preflight" in failed_check_names(
        gates["persistent_paths"]
    )
    assert "accepted_runtime_restart_unit_present" in failed_check_names(
        gates["restart_recovery_units"]
    )
    assert "backup_asset_present" in failed_check_names(gates["backup_rollback_rehearsal"])
    assert "worker_network_internal_only_no_published_ports" in failed_check_names(
        gates["hermes_worker_isolation"]
    )
    # Implementation deletion is proven by the deterministic import/no-network
    # probe, not by the file-name scan (other runtime files legitimately
    # reference R2 entrypoints).
    assert "r2_disabled_import_and_settings_make_no_network_call" in failed_check_names(
        gates["r2_optional"]
    )
    assert "schedules_table_survives_db_reopen" in failed_check_names(
        gates["scheduler_durability"]
    )
    assert payload["overall"]["deployment_readiness"] == "FAIL"


def test_negative_secret_env_fixture_fails_hygiene_and_redacts(
    valid_fixture: Path, tmp_path: Path
) -> None:
    release = copy_fixture(valid_fixture, tmp_path)
    canary_env = "CANARY_ENV_SECRET_DO_NOT_LEAK_7c2b"
    (release / ".env").write_text(f"TELEGRAM_BOT_TOKEN={canary_env}\n", encoding="utf-8")
    fake_key = "sk-QAONLYFAKEKEY0123456789abcdef"
    (release / "deploy/cloud/leak.py").write_text(f'LEAKED = "{fake_key}"\n', encoding="utf-8")
    (release / "deploy/cloud/cloud.env.example").write_text(
        "TELEGRAM_BOT_TOKEN=prod-literal-9f8a7b6c\n", encoding="utf-8"
    )
    work = tmp_path / "work"
    completed, payload = run_harness(release, work, "--only-gates", "release_hygiene")
    gates = gates_by_id(payload)
    gate = gates["release_hygiene"]
    assert completed.returncode == 2
    assert gate["status"] == "FAIL"
    failed = failed_check_names(gate)
    assert "no_env_files_except_examples" in failed
    assert "no_hardcoded_secrets_in_shipping_files" in failed
    raw_json = (work / "acceptance-results.json").read_text(encoding="utf-8")
    stdout_text = completed.stdout
    assert canary_env not in raw_json
    assert canary_env not in stdout_text
    assert fake_key not in raw_json
    assert fake_key not in stdout_text
    assert "prod-literal-9f8a7b6c" not in raw_json
    assert "prod-literal-9f8a7b6c" not in stdout_text
    assert payload["redaction"]["hits"] > 0
    assert "REDACTED" in raw_json


def test_negative_topology_tmp_paths_and_restart_policy(
    valid_fixture: Path, tmp_path: Path
) -> None:
    release = copy_fixture(valid_fixture, tmp_path)
    (release / "deploy/cloud/bad-override.service").write_text(
        """[Unit]
Description=bad override
[Service]
ExecStart=/usr/bin/python -m apps.run_lite
Environment=QUEUE_BACKEND=arq
Environment=DATABASE_URL=postgresql+asyncpg://x:x@postgres:5432/sahayak
Environment=TELEGRAM_MODE=webhook
Environment=SAHAYAK_TASK_RESULTS_DIR=/tmp/sahayak-results
Restart=no
[Install]
WantedBy=multi-user.target
""",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    completed, payload = run_harness(
        release,
        work,
        "--only-gates",
        "runtime_topology,persistent_paths,restart_recovery_units",
    )
    gates = gates_by_id(payload)
    assert completed.returncode == 2
    assert gates["runtime_topology"]["status"] == "FAIL"
    assert "no_silent_postgres_redis_arq_webhook_switch_in_deploy_config" in failed_check_names(
        gates["runtime_topology"]
    )
    assert gates["persistent_paths"]["status"] == "FAIL"
    assert "no_ephemeral_tmp_tmpfs_for_persistent_stores" in failed_check_names(
        gates["persistent_paths"]
    )
    assert gates["restart_recovery_units"]["status"] == "FAIL"
    assert "runtime_units_auto_restart_on_failure_or_always" in failed_check_names(
        gates["restart_recovery_units"]
    )


def test_negative_worker_r2_scheduler_and_rollback_fixture(
    valid_fixture: Path, tmp_path: Path
) -> None:
    release = copy_fixture(valid_fixture, tmp_path)
    plugin = release / "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/__init__.py"
    plugin.write_text(
        plugin.read_text(encoding="utf-8").replace(
            "fallback_models=(),", 'fallback_models=("sahayak-qwen3-4b",),'
        ),
        encoding="utf-8",
    )
    compose = release / "deploy/cloud/hermes-worker.compose.yml"
    compose.write_text(
        compose.read_text(encoding="utf-8").replace(
            '    user: "10001:10001"\n',
            '    user: "10001:10001"\n    ports:\n      - "8080:80"\n'
            "    environment:\n      OPENAI_API_KEY: ${OPENAI_API_KEY}\n",
        ),
        encoding="utf-8",
    )
    env_example = release / ".env.example"
    env_example.write_text(
        env_example.read_text(encoding="utf-8").replace("R2_ENABLED=false", "R2_ENABLED=true"),
        encoding="utf-8",
    )
    (release / "core/cloud/r2.py").write_text(
        'import urllib.request\nurllib.request.urlopen("https://example.invalid", timeout=1)\n',
        encoding="utf-8",
    )
    (release / "core/scheduler/engine.py").write_text(
        '''"""In-memory-only scheduler (negative fixture)."""
class SchedulerEngine:
    def __init__(self):
        self.jobs = {}
    def run_due_schedules(self):
        return list(self.jobs)
''',
        encoding="utf-8",
    )
    (release / "deploy/cloud/scripts/rollback_rehearsal.py").write_text(
        """#!/usr/bin/env python3
import shutil
shutil.copy("/var/backups/sahayak/sahayak.db", "/var/lib/sahayak/data/sahayak.db")
""",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    completed, payload = run_harness(
        release,
        work,
        "--only-gates",
        "hermes_worker_isolation,r2_optional,scheduler_durability,backup_rollback_rehearsal",
    )
    gates = gates_by_id(payload)
    assert completed.returncode == 2
    worker_failed = failed_check_names(gates["hermes_worker_isolation"])
    assert "worker_network_internal_only_no_published_ports" in worker_failed
    assert "no_upstream_provider_key_in_worker_scope" in worker_failed
    assert "no_provider_or_model_fallback_in_hermes_worker" in worker_failed
    r2_failed = failed_check_names(gates["r2_optional"])
    assert "r2_disabled_by_default_and_not_enabled_by_deployment" in r2_failed
    assert "r2_network_operations_guarded_when_disabled" in r2_failed
    sched_failed = failed_check_names(gates["scheduler_durability"])
    assert "scheduled_state_uses_durable_database_not_memory_only" in sched_failed
    backup_failed = failed_check_names(gates["backup_rollback_rehearsal"])
    assert "rollback_targets_disposable_copy_and_never_auto_destroys_live_state" in backup_failed
    assert "rollback_rehearsal_verifies_integrity" in backup_failed


def test_cloud_inference_gate_untested_by_default_and_validates_evidence(
    valid_fixture: Path, tmp_path: Path
) -> None:
    work_default = tmp_path / "work_default"
    completed, payload = run_harness(
        valid_fixture, work_default, "--only-gates", "cloud_inference_real"
    )
    gate = gates_by_id(payload)["cloud_inference_real"]
    assert completed.returncode == 0
    assert gate["status"] == "UNTESTED"
    assert "UNTESTED locally" in gate["detail"]
    assert "Token Harbor" in gate["detail"]
    assert "hermes_real_inference" in gate["detail"]
    assert "local Ollama" in gate["detail"]
    assert "FakeLLM" in gate["detail"]

    head = _head_commit(valid_fixture)
    good_evidence = tmp_path / "cloud_inference_good.json"
    good_evidence.write_text(
        json.dumps(_cloud_inference_evidence(head)),
        encoding="utf-8",
    )
    work_good = tmp_path / "work_good"
    completed_good, payload_good = run_harness(
        valid_fixture,
        work_good,
        "--only-gates",
        "cloud_inference_real",
        "--inference-evidence",
        str(good_evidence),
    )
    gate_good = gates_by_id(payload_good)["cloud_inference_real"]
    assert completed_good.returncode == 0, completed_good.stdout + completed_good.stderr
    assert gate_good["status"] == "PASS", gate_good["checks"]

    bad_evidence = tmp_path / "cloud_inference_bad.json"
    bad_evidence.write_text(
        json.dumps(
            _cloud_inference_evidence(
                head,
                source_commit="0" * 40,
                path="normal_chat",
                provider="ollama",
                model="ollama_chat/gemma3:4b",
                model_evidence={"model_observed": "gemma3:4b", "source": "guess"},
                usage={},
                real_inference=False,
                fake_llm_used=True,
                deterministic_fallback_used=True,
                local_ollama_used=True,
                local_ollama_required=True,
                reply_text="[fake] আপনি লিখেছেন: hi",
            )
        ),
        encoding="utf-8",
    )
    work_bad = tmp_path / "work_bad"
    completed_bad, payload_bad = run_harness(
        valid_fixture,
        work_bad,
        "--only-gates",
        "cloud_inference_real",
        "--inference-evidence",
        str(bad_evidence),
    )
    gate_bad = gates_by_id(payload_bad)["cloud_inference_real"]
    assert completed_bad.returncode == 2
    assert gate_bad["status"] == "FAIL"
    failed = failed_check_names(gate_bad)
    assert "evidence_source_commit_matches_head" in failed
    assert "evidence_provider_is_tokenharbor" in failed
    assert "evidence_marks_real_inference" in failed
    assert "evidence_not_fake_or_deterministic_llm" in failed
    assert "evidence_model_is_cloud_provider_model_not_ollama_or_fake" in failed
    assert "evidence_model_evidence_matches_provider_response" in failed
    assert "evidence_has_real_token_usage" in failed
    assert "evidence_no_local_ollama_dependency" in failed
    assert "evidence_reply_is_non_fake_nonempty" in failed


def _tiny_git_repo(path: Path) -> Path:
    path.mkdir()
    (path / "app.py").write_text("print('v1')\n", encoding="utf-8")
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(path.parent),
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "COMSPEC": os.environ.get("COMSPEC", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
    }
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        ["git", "tag", "accepted-tag"],
    ):
        subprocess.run(command, cwd=str(path), env=env, check=True, capture_output=True, text=True)
    return path


def test_source_identity_gate_valid_invalid(tmp_path: Path) -> None:
    repo = _tiny_git_repo(tmp_path / "tiny")

    work_ok = tmp_path / "work_ok"
    completed, payload = run_harness(
        repo, work_ok, "--only-gates", "source_identity", "--accepted-ref", "accepted-tag"
    )
    assert completed.returncode == 0
    assert gates_by_id(payload)["source_identity"]["status"] == "PASS"

    (repo / "app.py").write_text("print('dirty')\n", encoding="utf-8")
    work_dirty = tmp_path / "work_dirty"
    completed_dirty, payload_dirty = run_harness(
        repo, work_dirty, "--only-gates", "source_identity", "--accepted-ref", "accepted-tag"
    )
    gate_dirty = gates_by_id(payload_dirty)["source_identity"]
    assert completed_dirty.returncode == 2
    assert gate_dirty["status"] == "FAIL"
    assert "tracked_worktree_clean" in failed_check_names(gate_dirty)

    work_wrong = tmp_path / "work_wrong"
    completed_wrong, payload_wrong = run_harness(
        repo, work_wrong, "--only-gates", "source_identity", "--accepted-ref", "missing-tag"
    )
    gate_wrong = gates_by_id(payload_wrong)["source_identity"]
    assert completed_wrong.returncode == 2
    assert "accepted_ref_resolves" in failed_check_names(gate_wrong)
