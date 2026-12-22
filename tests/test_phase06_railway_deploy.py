"""Offline static validation for Railway Service packaging (Phase 06).

No Docker build, Railway CLI, network call, or credential is used here.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile.railway"
RAILWAY_TOML = ROOT / "railway.toml"
ENV_TEMPLATE = ROOT / "deploy" / "railway" / "railway.env.example"
ENTRYPOINT = ROOT / "deploy" / "railway" / "entrypoint.sh"
SUPERVISOR = ROOT / "scripts" / "railway_supervisor.py"
BRIDGE = ROOT / "benchmarks" / "hermes" / "bridge_serve.py"
BRIDGE_PROXY = ROOT / "deploy" / "cloud" / "hermes" / "bridge-proxy" / "bridge_proxy.py"
DOCS = ROOT / "docs" / "phase06" / "railway-deployment.md"
ROLLBACK = ROOT / "deploy" / "railway" / "rollback-plan.md"
DOCKERIGNORE = ROOT / ".dockerignore"

SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b"),  # Telegram bot token
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in _text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep == "=", f"malformed env line: {raw!r}"
        assert key not in values, f"duplicate env key: {key}"
        values[key] = value
    return values


def test_dockerfile_uses_locked_project_dependencies() -> None:
    text = _text(DOCKERFILE)
    assert "FROM python:3.14.11-slim" in text
    assert "COPY pyproject.toml uv.lock README.md ./" in text
    assert "uv sync --frozen --no-dev" in text
    assert "uv.lock" in text
    assert "pip install ." not in text
    assert "pip install -e" not in text
    assert "--no-deps" not in text  # no ad-hoc dependency bypass
    assert "COPY --from=builder /opt/venv /opt/venv" in text


def test_dockerfile_copies_runtime_bridge_proxy_supervisor_and_entrypoint() -> None:
    text = _text(DOCKERFILE)
    assert ENTRYPOINT.is_file()
    assert SUPERVISOR.is_file()
    assert BRIDGE.is_file()
    assert BRIDGE_PROXY.is_file()
    assert "COPY --chown=10001:10001 scripts ./scripts" in text
    assert "scripts/railway_supervisor.py" in _text(ENTRYPOINT)
    assert (
        "COPY --chown=10001:10001 deploy/railway/entrypoint.sh /app/deploy/railway/entrypoint.sh"
    ) in text
    assert (
        "COPY --chown=10001:10001 benchmarks/hermes/bridge_serve.py "
        "/app/benchmarks/hermes/bridge_serve.py"
    ) in text
    assert (
        "COPY --chown=10001:10001 deploy/cloud/hermes/bridge-proxy/bridge_proxy.py "
        "/app/deploy/cloud/hermes/bridge-proxy/bridge_proxy.py"
    ) in text
    # Supervisor resolves exactly these paths under ROOT=/app.
    assert 'ROOT / "benchmarks" / "hermes" / "bridge_serve.py"' in _text(SUPERVISOR)
    assert '"hermes" / "bridge-proxy" / "bridge_proxy.py"' in _text(SUPERVISOR)


def test_dockerfile_excludes_secrets_and_non_runtime_paths() -> None:
    text = _text(DOCKERFILE)
    copy_lines = [line.strip() for line in text.splitlines() if line.strip().startswith("COPY")]
    assert copy_lines, "Dockerfile must copy runtime files"
    for line in copy_lines:
        assert not re.search(r"\bCOPY\s+\.\s+\.", line), f"broad COPY: {line}"
        assert "benchmarks/cloud" not in line, f"bench/secrets copied: {line}"
        assert "daily_budget" not in line, f"ledger copied: {line}"
        if "deploy/phase05-acceptance" in line:
            # The Sandbox task runner ships these runtime scripts into the
            # ephemeral Sandbox so checkpoint copies never go stale; nothing
            # else from the acceptance directory may enter the runtime image.
            assert line.split()[-1].endswith(
                (
                    "deploy/phase05-acceptance/run_acceptance.py",
                    "deploy/phase05-acceptance/sahayak_workbook.py",
                    "deploy/phase05-acceptance/sahayak_sheetcalc.py",
                )
            ), f"unexpected acceptance file copied: {line}"
        assert "tests/" not in line and "docs/" not in line, f"dev docs/tests copied: {line}"
        assert "var/" not in line, f"var copied: {line}"
        assert ".env" not in line, f"env file copied: {line}"
        if "benchmarks/" in line:
            assert "benchmarks/hermes/bridge_serve.py" in line, f"unexpected benchmark: {line}"
        if "deploy/cloud/" in line:
            assert "deploy/cloud/hermes/bridge-proxy/bridge_proxy.py" in line, (
                f"unexpected deploy/cloud file: {line}"
            )
        assert "deploy/railway/railway.env.example" not in line
        assert "deploy/railway/rollback-plan.md" not in line
    # No credential-bearing ENV/ARG instructions.
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("ENV ", "ARG ")):
            upper = line.upper()
            assert "TOKEN" not in upper and "SECRET" not in upper and "PASSWORD" not in upper
            assert "API_KEY" not in upper and "MASTER_ENCRYPTION_KEY" not in upper
    for pattern in SECRET_PATTERNS:
        assert not pattern.search(text), f"credential-like value in Dockerfile: {pattern.pattern}"


def test_dockerfile_has_no_nested_docker_reliance() -> None:
    lowered = _text(DOCKERFILE).lower()
    for forbidden in (
        "/var/run/docker.sock",
        "docker.sock",
        "docker compose",
        "docker build",
        "docker run",
        "docker-cli",
        "install docker",
        "pip install docker",
        "docker.io/library/docker",
    ):
        assert forbidden not in lowered, f"nested Docker reliance: {forbidden}"
    run_lines = [line for line in lowered.splitlines() if line.strip().startswith("run ")]
    assert all("docker" not in line for line in run_lines), "RUN must not invoke Docker"
    assert "hermes-worker" not in lowered


def test_dockerfile_entrypoint_user_and_persistent_mount_layout() -> None:
    text = _text(DOCKERFILE)
    assert 'CMD ["/app/deploy/railway/entrypoint.sh"]' in text
    assert "ENTRYPOINT" not in text
    assert "USER root" in text
    assert "groupadd --system --gid 10001 sahayak" in text
    assert "useradd --system --uid 10001" in text
    assert "chown -R 10001:10001 /data/sahayak /run/sahayak" in text
    entrypoint = ENTRYPOINT.read_text(encoding="utf-8")
    assert "setpriv --reuid=10001 --regid=10001 --clear-groups" in entrypoint
    assert 'SAHAYAK_DATA_ROOT="/data/sahayak"' in text
    assert 'SAHAYAK_LITE_DATA_DIR="/data/sahayak"' in text
    assert "mkdir -p /data/sahayak" in text
    assert "ln -s /data/sahayak /app/data" in text
    assert "chmod 0755 /app/deploy/railway/entrypoint.sh" in text
    assert "STOPSIGNAL SIGTERM" in text
    assert "PYTHONUNBUFFERED=1" in text
    assert "EXPOSE" not in text
    assert "HEALTHCHECK" not in text
    assert "uvicorn" not in text.lower()


def test_railway_toml_builder_restart_and_single_replica() -> None:
    data = tomllib.loads(_text(RAILWAY_TOML))
    build = data["build"]
    deploy = data["deploy"]
    assert build["builder"] == "DOCKERFILE"
    assert build["dockerfilePath"] == "Dockerfile.railway"
    assert deploy["startCommand"] == "/app/deploy/railway/entrypoint.sh"
    assert deploy["restartPolicyType"] == "ALWAYS"
    assert deploy["restartPolicyMaxRetries"] >= 1
    assert "healthcheckPath" not in deploy
    assert "healthcheckTimeout" not in deploy
    assert "numReplicas" not in deploy
    multi = deploy.get("multiRegionConfig", {})
    assert all(int(cfg.get("numReplicas", 1)) == 1 for cfg in multi.values())
    assert "volumes" not in data and "volume" not in data
    assert "variables" not in data
    for pattern in SECRET_PATTERNS:
        assert not pattern.search(_text(RAILWAY_TOML))


def test_env_template_is_placeholder_only_and_volume_consistent() -> None:
    values = _parse_env(ENV_TEMPLATE)
    required_placeholder_keys = (
        "TELEGRAM_BOT_TOKEN",
        "OWNER_TELEGRAM_ID",
        "MASTER_ENCRYPTION_KEY",
        "SAHAYAK_BRIDGE_TOKEN",
        "TOKEN_HARBOR_API_KEY",
    )
    for key in required_placeholder_keys:
        assert key in values
        assert values[key].startswith("replace-with-"), f"{key} must be a placeholder"
    assert values["QUEUE_BACKEND"] == "inline"
    assert values["TELEGRAM_MODE"] == "polling"
    assert values["SAHAYAK_BRIDGE_ENABLED"] == "true"
    assert values["SAHAYAK_BRIDGE_VISIBLE_MODEL"] == "sahayak-qwen37-flash"
    assert values["SAHAYAK_WORKER_PROXY_ENABLED"] == "true"
    assert values["SAHAYAK_WORKER_PROXY_TOKEN"].startswith("replace-with-")
    assert values["LLM_ALLOW_CLOUD"] == "true"
    assert values["LLM_MODEL_CLOUD"] == "openai/sahayak-qwen37-flash"
    assert values["LLM_BUDGET_MAX_REQUESTS"] == "300"
    assert values["LLM_BUDGET_MAX_INPUT_TOKENS"] == "10000000"
    assert values["LLM_BUDGET_MAX_OUTPUT_TOKENS"] == "500000"
    assert values["LLM_BUDGET_MAX_COST_USD"] == "1"
    assert values["LLM_BUDGET_ROLLING_WINDOW_SECONDS"] == "86400"
    assert values["LLM_CLOUD_BASE_URL"] == "http://127.0.0.1:8791/v1"
    assert values["LLM_CLOUD_API_KEY"] == ""
    assert values["SAHAYAK_R2_ENABLED"] == "false"
    assert values["SAHAYAK_BEACON_ENABLED"] == "false"
    assert values["SAHAYAK_ACCEPTANCE_RUNNER"] == ("/app/scripts/railway_sandbox_task_runner.py")
    assert values["SAHAYAK_BRIDGE_TOKEN_FILE"] == "/run/sahayak/hermes-worker.token"
    assert values["SAHAYAK_TASK_NETWORK"] == "bridge"
    assert values["SAHAYAK_TASK_BRIDGE_URL"] == ""
    assert values["SAHAYAK_SANDBOX_CHECKPOINT"] == "sahaya-hermes-worker-v8"
    assert values["SAHAYAK_RAILWAY_PROJECT_ID"] == ("3dacb88b-4976-4b17-a691-522fe525fbda")
    assert values["SAHAYAK_RAILWAY_ENVIRONMENT_ID"] == ("5b2b6089-7798-49a6-af5d-2c1c578380d8")
    assert values["RAILWAY_TOKEN"].startswith("replace-with-")
    assert values["RAILWAY_API_TOKEN"] == ""
    assert values["DATABASE_URL"] == "sqlite+aiosqlite:////data/sahayak/sahayak.db"
    assert values["SAHAYAK_TASK_LEDGER"] == values["SAHAYAK_BRIDGE_LEDGER"]
    path_keys = (
        "SAHAYAK_DATA_ROOT",
        "SAHAYAK_LITE_DATA_DIR",
        "SAHAYAK_TASK_RESULTS_DIR",
        "SAHAYAK_TASK_SKILLS_DIR",
        "SAHAYAK_TASK_LEDGER",
        "SAHAYAK_BRIDGE_LEDGER",
        "LLM_BUDGET_STATE_PATH",
    )
    for key in path_keys:
        assert values[key].startswith("/data/sahayak"), f"{key} not on persistent volume"
    assert values["SAHAYAK_TASK_SKILLS_DIR"] == "/data/sahayak/hermes-skills"
    assert values["SAHAYAK_TASK_RESULTS_DIR"] == "/data/sahayak/agent-tasks"
    assert values["SAHAYAK_TASK_LEDGER"] == (
        "/data/sahayak/state/authorization/rolling_authorization_20261218.json"
    )
    assert values["SAHAYAK_TASK_LEDGER"] == values["SAHAYAK_BRIDGE_LEDGER"]
    assert values["LLM_BUDGET_STATE_PATH"] == ("/data/sahayak/state/llm_budget_state_20261218.json")
    text = _text(ENV_TEMPLATE)
    for pattern in SECRET_PATTERNS:
        assert not pattern.search(text), f"credential-like value in env template: {pattern.pattern}"
    for key, value in values.items():
        if key.endswith("_FILE"):
            assert value.startswith("/"), f"{key} must be an absolute path"
            continue
        if key in {"LLM_BUDGET_MAX_INPUT_TOKENS", "LLM_BUDGET_MAX_OUTPUT_TOKENS"}:
            continue
        if any(marker in key for marker in ("TOKEN", "KEY", "SECRET")):
            assert value == "" or value.startswith("replace-with-"), f"{key} must be placeholder"
        assert len(value) < 100
    assert "daily_budget.auth.json" in text


def test_dockerignore_and_docs_cover_safety_and_owner_actions() -> None:
    ignore = _text(DOCKERIGNORE)
    for entry in (".env", ".env.*", "data/", "var/", "tests/", "docs/", ".git/"):
        assert entry in ignore.splitlines(), f".dockerignore missing {entry}"
    docs = _text(DOCS)
    assert "https://docs.railway.com/reference/config-as-code" in docs
    assert "https://docs.railway.com/reference/pricing" in docs
    assert "accessed 2026-12-15" in docs
    assert "Dockerfile.railway" in docs
    assert "/data/sahayak" in docs
    assert "daily_budget.auth.json" in docs
    assert "railway volume add" in docs and "--mount-path /data/sahayak" in docs
    assert "railway up" in docs and "--detach --json" in docs
    assert "@railway/cli login" in docs
    assert "unverified" in docs.lower()
    assert "$5" in docs and "30 days" in docs
    assert "0.5 GB volume" in docs
    assert "owner-only" in docs.lower()
    assert "No nested Docker" in docs or "no nested Docker" in docs.lower()
    assert "entrypoint" in docs.lower()
    assert "railway_supervisor.py" in docs
    assert "bridge_serve.py" in docs and "bridge_proxy.py" in docs
    assert "rollback-plan.md" in docs
    assert "RAILWAY_TOKEN" in docs and "RAILWAY_API_TOKEN" in docs
    assert "blocker" in docs.lower()
    assert "graceful shutdown" in docs.lower()
    assert "logging" in docs.lower() and "monitoring" in docs.lower()
    assert "resources" in docs.lower()
    # Docs are not baked into the image.
    assert not any(
        line.strip().startswith("COPY") and "docs" in line
        for line in _text(DOCKERFILE).splitlines()
    )


def test_rollback_plan_covers_volume_backup_and_owner_safety() -> None:
    plan = _text(ROLLBACK)
    assert "not executed or tested" in plan
    assert "/data/sahayak" in plan
    assert "/data/sahayak-backups" in plan and "ephemeral" in plan
    assert "daily_budget.auth.json" in plan
    assert "outside the live data root" in plan
    assert "Never delete the volume" in plan
    assert "single replica" in plan.lower()
    assert "persistence_audit" in plan
    assert "@railway/cli" in plan
    for pattern in SECRET_PATTERNS:
        assert not pattern.search(plan), (
            f"credential-like value in rollback plan: {pattern.pattern}"
        )
