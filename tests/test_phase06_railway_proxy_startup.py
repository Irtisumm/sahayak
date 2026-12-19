"""Entrypoint test for Sandbox runner private-network bootstrap wiring."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def _run(script: str) -> subprocess.CompletedProcess[str]:
    shell = shutil.which("bash") or shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell unavailable")
    return subprocess.run(
        [shell, "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        check=False,
    )


def test_proxy_enabled_entrypoint_creates_ephemeral_token_and_runner_env() -> None:
    completed = _run(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/data/state/authorization" "$tmp/run"
cat > "$tmp/bin/python" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >> "$PY_STUB_LOG"
exit 0
STUB
chmod +x "$tmp/bin/python"
: > "$tmp/runner.py"
: > "$tmp/data/state/authorization/daily_budget.json"
: > "$tmp/data/state/authorization/daily_budget.auth.json"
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
export SAHAYAK_WORKER_PROXY_ENABLED="true"
export SAHAYAK_WORKER_PROXY_TOKEN="CANARY-worker-proxy-token"
export SAHAYAK_TASK_BRIDGE_URL="http://test.railway.internal:8791/v1"
export SAHAYAK_RAILWAY_PROJECT_ID="project-id"
export SAHAYAK_RAILWAY_ENVIRONMENT_ID="environment-id"
export RAILWAY_API_TOKEN="CANARY-railway-api-token"
export SAHAYAK_ACCEPTANCE_RUNNER="$tmp/runner.py"
export SAHAYAK_BRIDGE_TOKEN_FILE="$tmp/run/worker.token"
sh deploy/railway/entrypoint.sh
printf 'TOKEN_FILE_CONTENT=%s\n' "$(cat "$tmp/run/worker.token")"
cat "$PY_STUB_LOG"
"""
    )
    assert completed.returncode == 0, completed.stderr
    assert "TOKEN_FILE_CONTENT=CANARY-worker-proxy-token" in completed.stdout
    assert completed.stdout.strip().splitlines()[-1].endswith("scripts/railway_supervisor.py")
    for secret in (
        "CANARY-telegram-token",
        "CANARY-master-key",
        "CANARY-bridge-token",
        "CANARY-provider-key",
        "CANARY-worker-proxy-token",
        "CANARY-railway-api-token",
    ):
        assert secret not in completed.stderr
        assert secret not in completed.stdout.replace(
            "TOKEN_FILE_CONTENT=CANARY-worker-proxy-token", ""
        )


def test_proxy_enabled_entrypoint_requires_railway_token_without_leaking() -> None:
    completed = _run(
        """
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/data/state/authorization"
cat > "$tmp/bin/python" <<'STUB'
#!/bin/sh
exit 0
STUB
chmod +x "$tmp/bin/python"
: > "$tmp/runner.py"
: > "$tmp/data/state/authorization/daily_budget.json"
: > "$tmp/data/state/authorization/daily_budget.auth.json"
export PATH="$tmp/bin:$PATH"
export SAHAYAK_DATA_ROOT="$tmp/data"
export SAHAYAK_LITE_DATA_DIR="$tmp/data"
export TELEGRAM_BOT_TOKEN="CANARY-telegram-token"
export OWNER_TELEGRAM_ID="123456789"
export MASTER_ENCRYPTION_KEY="CANARY-master-key"
export SAHAYAK_BRIDGE_ENABLED="true"
export SAHAYAK_BRIDGE_TOKEN="CANARY-bridge-token"
export TOKEN_HARBOR_API_KEY="CANARY-provider-key"
export SAHAYAK_WORKER_PROXY_ENABLED="true"
export SAHAYAK_WORKER_PROXY_TOKEN="CANARY-worker-token"
export SAHAYAK_TASK_BRIDGE_URL="http://test.railway.internal:8791/v1"
export SAHAYAK_RAILWAY_PROJECT_ID="project-id"
export SAHAYAK_RAILWAY_ENVIRONMENT_ID="environment-id"
export SAHAYAK_ACCEPTANCE_RUNNER="$tmp/runner.py"
export SAHAYAK_BRIDGE_TOKEN_FILE="$tmp/worker.token"
unset RAILWAY_TOKEN RAILWAY_API_TOKEN || true
sh deploy/railway/entrypoint.sh
"""
    )
    assert completed.returncode == 2
    assert "RAILWAY_TOKEN or RAILWAY_API_TOKEN" in completed.stderr
    assert "CANARY" not in completed.stdout + completed.stderr
