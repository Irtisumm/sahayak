"""Focused lifecycle tests for the permanent Lite runtime."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from apps import run_lite


class _FakeFcntl(ModuleType):
    """Platform-neutral flock boundary; the VPS gate still tests the real kernel."""

    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def __init__(self) -> None:
        super().__init__("fcntl")
        self.operations: list[int] = []
        self.contended = False

    def flock(self, _fd: int, operation: int) -> None:
        self.operations.append(operation)
        if operation & self.LOCK_EX and self.contended:
            raise BlockingIOError("lock held")


def _use_fake_posix_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[_FakeFcntl, Path]:
    fake = _FakeFcntl()
    lock_file = tmp_path / "data" / "sahayak.lock"
    monkeypatch.setattr(run_lite.os, "name", "posix")
    monkeypatch.setattr(run_lite, "_LOCK_FILE", lock_file)
    monkeypatch.setattr(run_lite, "_POSIX_LOCK_HANDLE", None)
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    return fake, lock_file


def test_posix_lock_is_reacquirable_with_retained_pid_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, lock_file = _use_fake_posix_lock(monkeypatch, tmp_path)

    assert run_lite.acquire_single_instance_lock() == lock_file
    assert lock_file.read_text(encoding="utf-8") == str(run_lite.os.getpid())
    run_lite.release_single_instance_lock(lock_file)

    # A crash can leave exactly this file behind. Presence alone must not block boot.
    assert lock_file.is_file()
    assert run_lite.acquire_single_instance_lock() == lock_file
    run_lite.release_single_instance_lock(lock_file)
    assert lock_file.is_file()
    assert fake.operations == [
        fake.LOCK_EX | fake.LOCK_NB,
        fake.LOCK_UN,
        fake.LOCK_EX | fake.LOCK_NB,
        fake.LOCK_UN,
    ]


def test_posix_contention_refuses_a_second_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, _lock_file = _use_fake_posix_lock(monkeypatch, tmp_path)
    fake.contended = True

    assert run_lite.acquire_single_instance_lock() is None
    assert run_lite._POSIX_LOCK_HANDLE is None
    assert fake.operations == [fake.LOCK_EX | fake.LOCK_NB]


def test_windows_exclusive_create_behavior_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lock_file = tmp_path / "data" / "sahayak.lock"
    monkeypatch.setattr(run_lite.os, "name", "nt")
    monkeypatch.setattr(run_lite, "_LOCK_FILE", lock_file)
    monkeypatch.setattr(run_lite, "_POSIX_LOCK_HANDLE", None)

    assert run_lite.acquire_single_instance_lock() == lock_file
    assert run_lite.acquire_single_instance_lock() is None
    run_lite.release_single_instance_lock(lock_file)
    assert not lock_file.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires a real POSIX kernel")
def test_posix_kernel_releases_crash_lock_without_deleting_pid_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise real cross-process contention and crash recovery on Linux/VPS."""

    lock_file = tmp_path / "data" / "sahayak.lock"
    monkeypatch.setattr(run_lite, "_LOCK_FILE", lock_file)
    monkeypatch.setattr(run_lite, "_POSIX_LOCK_HANDLE", None)
    repo = Path(__file__).resolve().parents[1]
    child_prefix = (
        "import os\n"
        "from pathlib import Path\n"
        "from apps import run_lite\n"
        f"run_lite._LOCK_FILE = Path({str(lock_file)!r})\n"
        "run_lite._POSIX_LOCK_HANDLE = None\n"
    )

    assert run_lite.acquire_single_instance_lock() == lock_file
    try:
        contended = subprocess.run(
            [
                sys.executable,
                "-c",
                child_prefix + "assert run_lite.acquire_single_instance_lock() is None\n",
            ],
            cwd=repo,
            check=False,
        )
        assert contended.returncode == 0
    finally:
        run_lite.release_single_instance_lock(lock_file)

    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            child_prefix
            + "assert run_lite.acquire_single_instance_lock() == run_lite._LOCK_FILE\n"
            + "os._exit(0)\n",
        ],
        cwd=repo,
        check=False,
    )
    assert crashed.returncode == 0
    assert lock_file.is_file()

    assert run_lite.acquire_single_instance_lock() == lock_file
    run_lite.release_single_instance_lock(lock_file)
    assert lock_file.is_file()


def test_lock_preflight_recovers_stale_pid_and_refuses_live_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, lock_file = _use_fake_posix_lock(monkeypatch, tmp_path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text("424242", encoding="utf-8")

    recovered = run_lite.inspect_single_instance_lock(lock_file)
    assert recovered == {
        "ok": True,
        "status": "stale_recovered",
        "holder_pid": 424242,
        "lock_file": str(lock_file),
    }
    assert lock_file.is_file()
    assert lock_file.read_text(encoding="utf-8") == ""
    assert fake.operations == [fake.LOCK_EX | fake.LOCK_NB, fake.LOCK_UN]

    fake.operations.clear()
    assert run_lite.acquire_single_instance_lock() == lock_file
    assert lock_file.read_text(encoding="utf-8") == str(run_lite.os.getpid())
    run_lite.release_single_instance_lock(lock_file)

    fake.operations.clear()
    fake.contended = True
    lock_file.write_text("555555", encoding="utf-8")
    live = run_lite.inspect_single_instance_lock(lock_file)
    assert live["ok"] is False and live["status"] == "live"
    assert live["holder_pid"] == 555555
    assert lock_file.read_text(encoding="utf-8") == "555555"
    assert fake.LOCK_UN not in fake.operations
    assert run_lite._POSIX_LOCK_HANDLE is None


def test_check_lock_cli_reports_stale_and_refuses_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    fake, lock_file = _use_fake_posix_lock(monkeypatch, tmp_path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text("777777", encoding="utf-8")

    assert run_lite.main(["--check-lock", "--lock-file", str(lock_file)]) == 0
    raw = capsys.readouterr().out
    recovered = json.loads(raw[raw.rfind('{"holder_pid"') :])
    assert recovered["status"] == "stale_recovered"
    assert recovered["holder_pid"] == 777777

    lock_file.write_text("888888", encoding="utf-8")
    fake.contended = True
    assert run_lite.main(["--check-lock", "--lock-file", str(lock_file)]) == 1
    raw = capsys.readouterr().out
    live = json.loads(raw[raw.rfind('{"holder_pid"') :])
    assert live["status"] == "live" and live["holder_pid"] == 888888


def test_railway_entrypoint_has_posix_syntax_and_required_commands() -> None:
    import shutil

    repo = Path(__file__).resolve().parents[1]
    entrypoint = repo / "deploy/railway/entrypoint.sh"
    assert entrypoint.is_file()
    text = entrypoint.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n")
    assert "set -eu" in text
    for required in (
        "/data/sahayak",
        "python -m apps.persistence_audit",
        "python -m apps.run_lite --check-lock",
        'exec python "$APP_DIR/scripts/railway_supervisor.py"',
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_BRIDGE_LEDGER",
        "SAHAYAK_TASK_RESULTS_DIR",
        "SAHAYAK_LITE_DATA_DIR",
        "cloud_ops.py",
    ):
        assert required in text
    assert "set -x" not in text
    shell = shutil.which("sh") or shutil.which("bash")
    if shell is None:
        pytest.skip("POSIX shell not available on this host")
    completed = subprocess.run(
        [shell, "-n", str(entrypoint)], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


def _run_in_bash(script: str) -> subprocess.CompletedProcess[str]:
    import shutil

    shell = shutil.which("bash") or shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell not available on this host")
    repo = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [shell, "-c", script], cwd=repo, capture_output=True, text=True, check=False
    )


def test_entrypoint_refuses_missing_and_placeholder_env_without_echoing_values() -> None:
    missing = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset TELEGRAM_BOT_TOKEN OWNER_TELEGRAM_ID MASTER_ENCRYPTION_KEY || true
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
sh deploy/railway/entrypoint.sh
"""
    )
    assert missing.returncode == 2
    assert "TELEGRAM_BOT_TOKEN" in missing.stderr

    placeholder = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export TELEGRAM_BOT_TOKEN="replace-with-CANARY-token"
export OWNER_TELEGRAM_ID="replace-with-CANARY-owner"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
sh deploy/railway/entrypoint.sh
"""
    )
    assert placeholder.returncode == 2
    assert "TELEGRAM_BOT_TOKEN" in placeholder.stderr
    assert "CANARY" not in placeholder.stdout + placeholder.stderr


def test_entrypoint_preflights_persistence_and_lock_then_execs_lite_runtime() -> None:
    completed = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/data"
cat > "$tmp/bin/python" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >> "$PY_STUB_LOG"
exit 0
STUB
chmod +x "$tmp/bin/python"
export PATH="$tmp/bin:$PATH"
export PY_STUB_LOG="$tmp/calls.log"
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export TELEGRAM_BOT_TOKEN="CANARY-telegram-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
export SAHAYAK_BRIDGE_ENABLED="false"
: > "$tmp/data/sahayak.db"
sh deploy/railway/entrypoint.sh
cat "$PY_STUB_LOG"
"""
    )
    assert completed.returncode == 0, completed.stderr
    calls = completed.stdout.strip().splitlines()
    assert any("-m apps.persistence_audit --database" in call for call in calls)
    assert any("-m apps.run_lite --check-lock" in call for call in calls)
    assert calls[-1].endswith("scripts/railway_supervisor.py")
    combined = completed.stdout + completed.stderr
    assert "CANARY-telegram-token" not in combined
    assert "CANARY-master-key" not in combined


def test_entrypoint_refuses_bridge_without_authorization_pair_without_leaking() -> None:
    completed = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export TELEGRAM_BOT_TOKEN="CANARY-telegram-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
export SAHAYAK_BRIDGE_ENABLED="true"
export SAHAYAK_BRIDGE_TOKEN="CANARY-bridge-token"
export TOKEN_HARBOR_API_KEY="CANARY-provider-key"
export SAHAYAK_TASK_LEDGER="$tmp/data/state/authorization/daily_budget.json"
export SAHAYAK_BRIDGE_LEDGER="$SAHAYAK_TASK_LEDGER"
sh deploy/railway/entrypoint.sh
"""
    )
    assert completed.returncode == 2
    assert "authorization ledger or matching marker missing" in completed.stderr
    combined = completed.stdout + completed.stderr
    assert "CANARY-bridge-token" not in combined
    assert "CANARY-provider-key" not in combined


def test_entrypoint_rejects_invalid_env_and_unsafe_paths() -> None:
    whitespace = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export SAHAYAK_BRIDGE_ENABLED="false"
export TELEGRAM_BOT_TOKEN="   "
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
sh deploy/railway/entrypoint.sh
"""
    )
    assert whitespace.returncode == 2
    assert "TELEGRAM_BOT_TOKEN" in whitespace.stderr
    assert "CANARY-master-key" not in whitespace.stdout + whitespace.stderr

    bad_bool = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export SAHAYAK_BRIDGE_ENABLED="sometimes"
export TELEGRAM_BOT_TOKEN="test-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="test-master-key"
sh deploy/railway/entrypoint.sh
"""
    )
    assert bad_bool.returncode == 2
    assert "SAHAYAK_BRIDGE_ENABLED must be true or false" in bad_bool.stderr

    shared = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export SAHAYAK_BRIDGE_ENABLED="true"
export TELEGRAM_BOT_TOKEN="test-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="test-master-key"
export SAHAYAK_BRIDGE_TOKEN="CANARY-shared-secret"
export TOKEN_HARBOR_API_KEY="CANARY-shared-secret"
sh deploy/railway/entrypoint.sh
"""
    )
    assert shared.returncode == 2
    assert "must differ" in shared.stderr
    assert "CANARY-shared-secret" not in shared.stdout + shared.stderr

    outside = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export SAHAYAK_BRIDGE_ENABLED="false"
export TELEGRAM_BOT_TOKEN="test-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="test-master-key"
export DATABASE_URL="sqlite+aiosqlite:///$tmp/outside/sahayak.db"
sh deploy/railway/entrypoint.sh
"""
    )
    assert outside.returncode == 2
    assert "must stay under SAHAYAK_DATA_ROOT" in outside.stderr

    symlip = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/data" "$tmp/outside"
: > "$tmp/outside/real.db"
if ! ln -s "$tmp/outside/real.db" "$tmp/data/sahayak.db" 2>/dev/null; then
  exit 77
fi
if [ ! -L "$tmp/data/sahayak.db" ]; then
  exit 77
fi
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export SAHAYAK_BRIDGE_ENABLED="false"
export TELEGRAM_BOT_TOKEN="test-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="test-master-key"
sh deploy/railway/entrypoint.sh
"""
    )
    if symlip.returncode == 77:
        pytest.skip("symlink creation is not permitted on this host")
    assert symlip.returncode == 2
    assert "symbolic-link SQLite database path" in symlip.stderr


def test_entrypoint_validates_bridge_authorization_pair_via_cloud_ops() -> None:
    completed = _run_in_bash(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/data/state/authorization"
cat > "$tmp/bin/python" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >> "$PY_STUB_LOG"
exit 0
STUB
chmod +x "$tmp/bin/python"
printf '{"auth_id":"synthetic"}\n' > "$tmp/data/state/authorization/daily_budget.json"
printf '{"auth_id":"synthetic"}\n' > "$tmp/data/state/authorization/daily_budget.auth.json"
export PATH="$tmp/bin:$PATH"
export PY_STUB_LOG="$tmp/calls.log"
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export TELEGRAM_BOT_TOKEN="CANARY-telegram-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
export SAHAYAK_BRIDGE_ENABLED="true"
export SAHAYAK_BRIDGE_TOKEN="CANARY-bridge-token"
export TOKEN_HARBOR_API_KEY="CANARY-provider-key"
sh deploy/railway/entrypoint.sh
cat "$PY_STUB_LOG"
"""
    )
    assert completed.returncode == 0, completed.stderr
    calls = completed.stdout.strip().splitlines()
    assert any("scripts/cloud_ops.py validate-auth-pair --ledger" in call for call in calls)
    assert any("--marker" in call and call.endswith("daily_budget.auth.json") for call in calls)
    assert calls[-1].endswith("scripts/railway_supervisor.py")
    combined = completed.stdout + completed.stderr
    assert "CANARY-bridge-token" not in combined
    assert "CANARY-provider-key" not in combined
