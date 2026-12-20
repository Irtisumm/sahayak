"""Mock-CLI tests for the verified-checkpoint Railway Sandbox harness.

No Railway CLI process, network call, Docker daemon, or credential is used.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from core.hermes_runtime import railway_sandbox as rs

TOKEN = "synthetic-worker-token-123456"


def _env_values(**overrides: Any) -> dict[str, str]:
    values = {
        "SAHAYAK_BRIDGE_URL": "http://bridge-proxy.railway.internal:8791/v1",
        "SAHAYAK_BRIDGE_MODEL": "sahayak-qwen37-flash",
        "SAHAYAK_BRIDGE_TOKEN": TOKEN,
        "SAHAYAK_BRIDGE_MAX_OUTPUT": "16384",
    }
    values.update({key: value for key, value in overrides.items() if value is not None})
    return values


def _env_file(tmp_path: Path, **overrides: Any) -> Path:
    path = tmp_path / "sandbox.env"
    values = _env_values(**overrides)
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return path


class FakeCLI:
    """Stands in for subprocess.run; records argv/env without executing anything."""

    def __init__(
        self,
        responses: dict[str, int] | None = None,
        exceptions: dict[str, BaseException] | None = None,
    ) -> None:
        self.responses = responses or {}
        self.exceptions = exceptions or {}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), dict(kwargs)))
        operation = argv[2] if len(argv) > 2 else ""
        if operation in self.exceptions:
            raise self.exceptions[operation]
        return subprocess.CompletedProcess(
            argv,
            self.responses.get(operation, 0),
            stdout="safe output",
            stderr="synthetic-secret-stderr",
        )

    @property
    def operations(self) -> list[str]:
        return [argv[2] for argv, _kwargs in self.calls]


def _options(argv: list[str]) -> set[str]:
    return {token for token in argv if token.startswith("--") and token != "--"}


def test_create_argv_uses_only_verified_checkpoint_flags(tmp_path: Path) -> None:
    env_file = _env_file(tmp_path)
    argv = rs.create_argv(
        checkpoint="sahayak-worker-v1",
        env_file=env_file,
        idle_timeout_minutes=20,
        private_network=True,
        project="project-id",
        environment="environment-id",
    )
    assert argv[:4] == ["railway", "sandbox", "create", "--checkpoint"]
    assert argv[argv.index("--checkpoint") + 1] == "sahayak-worker-v1"
    assert argv[argv.index("--idle-timeout-minutes") + 1] == "20"
    assert argv[argv.index("--env-file") + 1] == str(env_file)
    assert "--private-network" in argv
    assert argv[argv.index("--project") + 1] == "project-id"
    assert argv[argv.index("--environment") + 1] == "environment-id"
    assert "--template" not in argv and "--image" not in argv
    assert _options(argv) <= rs.CREATE_OPTIONS
    assert "TOKEN_HARBOR_API_KEY" not in " ".join(argv)


def test_parse_sandbox_id_from_create_json() -> None:
    assert rs.parse_sandbox_id('{"id": "sbx-123", "status": "RUNNING"}') == "sbx-123"
    assert rs.parse_sandbox_id('{"sandboxId": "abc_9"}') == "abc_9"
    assert rs.parse_sandbox_id('{"nested": {"id": "sbx-nested"}}') == "sbx-nested"
    assert rs.parse_sandbox_id("sandbox sbx_text_123 ready") == "sbx_text_123"
    assert rs.parse_sandbox_id("") is None
    assert rs.parse_sandbox_id("no id here") is None


def test_exec_destroy_and_checkpoint_argv_use_verified_flags(tmp_path: Path) -> None:
    exec_default = rs.exec_argv(["docker", "ps"], timeout_seconds=45)
    assert exec_default == ["railway", "sandbox", "exec", "--timeout", "45", "--", "docker", "ps"]
    assert _options(exec_default[: exec_default.index("--")]) <= rs.EXEC_OPTIONS

    exec_explicit = rs.exec_argv(
        ["sh", "-lc", "true"],
        timeout_seconds=30,
        sandbox_id="sbx-123",
        project="p",
        environment="e",
    )
    assert exec_explicit[:6] == ["railway", "sandbox", "exec", "--id", "sbx-123", "--timeout"]
    assert exec_explicit[exec_explicit.index("--") + 1 :] == ["sh", "-lc", "true"]
    assert _options(exec_explicit[: exec_explicit.index("--")]) <= rs.EXEC_OPTIONS

    destroy_default = rs.destroy_argv()
    assert destroy_default == ["railway", "sandbox", "destroy"]
    assert _options(destroy_default) <= rs.DESTROY_OPTIONS
    destroy_explicit = rs.destroy_argv(sandbox_id="sbx-123")
    assert destroy_explicit == ["railway", "sandbox", "destroy", "--id", "sbx-123"]

    checkpoint_argv = rs.checkpoint_create_argv("sahayak-worker-v1", sandbox_id="sbx-123")
    assert checkpoint_argv == [
        "railway",
        "sandbox",
        "checkpoint",
        "create",
        "sahayak-worker-v1",
        "--id",
        "sbx-123",
    ]
    assert _options(checkpoint_argv) <= rs.CHECKPOINT_CREATE_OPTIONS


@pytest.mark.parametrize(
    "name",
    ["", "replace-with-checkpoint", "bad name", "-leading", "a" * 64, "x/y", "a" * 80],
)
def test_checkpoint_name_validation_fails_closed(name: str) -> None:
    with pytest.raises(rs.SandboxConfigError):
        rs.validate_checkpoint_name(name)


@pytest.mark.parametrize(
    "url",
    [
        "http://bridge-proxy.railway.internal:8791/v1",
        "http://172.30.0.2:8791/v1",
        "https://172.30.0.2:8791/v1",
    ],
)
def test_bridge_url_accepts_private_railway_targets(url: str) -> None:
    assert rs.validate_bridge_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://host.docker.internal:8791/v1",
        "http://127.0.0.1:8791/v1",
        "http://localhost:8791/v1",
        "http://0.0.0.0:8791/v1",
        "http://169.254.169.254/v1",
        "http://public.example:8791/v1",
        "http://bridge-proxy.railway.internal:8791/other",
        "http://user:pass@bridge-proxy.railway.internal:8791/v1",
        "http://bridge-proxy.railway.internal:8791/v1?x=1",
        "ftp://bridge-proxy.railway.internal:8791/v1",
    ],
)
def test_bridge_url_rejects_unverified_or_unsafe_targets(url: str) -> None:
    with pytest.raises(rs.SandboxConfigError):
        rs.validate_bridge_url(url)


def test_bootstrap_env_file_accepts_scoped_worker_config(tmp_path: Path) -> None:
    env = rs.parse_bootstrap_env_file(_env_file(tmp_path))
    assert env["SAHAYAK_BRIDGE_MODEL"] == "sahayak-qwen37-flash"
    assert env["SAHAYAK_BRIDGE_TOKEN"] == TOKEN
    assert env["SAHAYAK_BRIDGE_MAX_OUTPUT"] == "16384"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TOKEN_HARBOR_API_KEY", "replace-with-owner-token-harbor-key"),
        ("LLM_CLOUD_API_KEY", "synthetic-cloud-key-123456"),
        ("OPENAI_API_KEY", "synthetic-openai-key-123456"),
        ("GEMINI_API_KEY", "synthetic-gemini-key-123456"),
        ("UPSTREAM_TOKEN", "synthetic-upstream-token-123456"),
        ("SAHAYAK_WORKER_PROXY_TOKEN", "synthetic-proxy-token-123456"),
        ("MASTER_ENCRYPTION_KEY", "synthetic-master-key-123456"),
        ("SAHAYAK_BRIDGE_TOKEN", "replace-with-owner-scoped-token"),
        ("SAHAYAK_BRIDGE_TOKEN", "short"),
        ("SAHAYAK_BRIDGE_MODEL", "sahayak-gpt-4o-mini"),
        ("SAHAYAK_TASK_SKILLS_DIR", "relative/skills"),
        ("SAHAYAK_UNKNOWN_VAR", "synthetic-value"),
    ],
)
def test_bootstrap_env_rejects_provider_secrets_placeholders_and_unknowns(
    tmp_path: Path, key: str, value: str
) -> None:
    env_file = _env_file(tmp_path, **{key: value})
    with pytest.raises(rs.SandboxConfigError):
        rs.parse_bootstrap_env_file(env_file)


def test_bootstrap_env_rejects_missing_duplicate_and_malformed_lines(tmp_path: Path) -> None:
    missing = tmp_path / "missing.env"
    missing.write_text("SAHAYAK_BRIDGE_URL=http://bridge-proxy.railway.internal:8791/v1\n")
    with pytest.raises(rs.SandboxConfigError):
        rs.parse_bootstrap_env_file(missing)

    duplicate = tmp_path / "duplicate.env"
    text = _env_file(tmp_path).read_text(encoding="utf-8")
    duplicate.write_text(text + f"SAHAYAK_BRIDGE_TOKEN={TOKEN}\n", encoding="utf-8")
    with pytest.raises(rs.SandboxConfigError):
        rs.parse_bootstrap_env_file(duplicate)

    malformed = tmp_path / "malformed.env"
    malformed.write_text("THIS IS NOT AN ENV LINE\n")
    with pytest.raises(rs.SandboxConfigError):
        rs.parse_bootstrap_env_file(malformed)

    with pytest.raises(rs.SandboxConfigError):
        rs.parse_bootstrap_env_file(Path("relative/sandbox.env"))


def test_cli_environment_strips_provider_and_app_secrets_but_keeps_railway_auth() -> None:
    base = {
        "PATH": "/usr/bin",
        "RAILWAY_TOKEN": "railway-cli-token",
        "RAILWAY_API_TOKEN": "railway-api-token",
        "TOKEN_HARBOR_API_KEY": "provider-secret",
        "LLM_CLOUD_API_KEY": "cloud-secret",
        "OPENAI_API_KEY": "openai-secret",
        "SAHAYAK_BRIDGE_TOKEN": "upstream-secret",
        "SAHAYAK_WORKER_PROXY_TOKEN": "proxy-secret",
        "SAHAYAK_R2_SECRET_ACCESS_KEY": "r2-secret",
        "TELEGRAM_BOT_TOKEN": "telegram-secret",
    }
    clean = rs.sanitized_cli_env(base)
    assert clean["PATH"] == "/usr/bin"
    assert clean["RAILWAY_TOKEN"] == "railway-cli-token"
    assert clean["RAILWAY_API_TOKEN"] == "railway-api-token"
    for forbidden in (
        "TOKEN_HARBOR_API_KEY",
        "LLM_CLOUD_API_KEY",
        "OPENAI_API_KEY",
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_WORKER_PROXY_TOKEN",
        "SAHAYAK_R2_SECRET_ACCESS_KEY",
        "TELEGRAM_BOT_TOKEN",
    ):
        assert forbidden not in clean


def test_session_runs_create_exec_destroy_and_passes_sanitized_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAILWAY_TOKEN", "railway-cli-token")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "provider-secret")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "upstream-secret")
    env_file = _env_file(tmp_path)
    cli = FakeCLI()
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with runner.session(
        checkpoint="sahayak-worker-v1",
        env_file=env_file,
        idle_timeout_minutes=20,
    ) as sandbox:
        output = sandbox.exec(["docker", "run", "--rm", "hermes-worker:v1"], timeout_seconds=30)

    assert output == "safe output"
    assert cli.operations == ["create", "exec", "destroy"]
    create_call = cli.calls[0]
    assert "--checkpoint" in create_call[0] and "sahayak-worker-v1" in create_call[0]
    assert "--private-network" in create_call[0]
    for _argv, kwargs in cli.calls:
        assert "TOKEN_HARBOR_API_KEY" not in kwargs["env"]
        assert "SAHAYAK_BRIDGE_TOKEN" not in kwargs["env"]
        assert kwargs["env"]["RAILWAY_TOKEN"] == "railway-cli-token"
        assert kwargs["shell"] is False
    exec_call = cli.calls[1]
    assert exec_call[0][exec_call[0].index("--") + 1 :] == [
        "docker",
        "run",
        "--rm",
        "hermes-worker:v1",
    ]
    assert "--id" not in exec_call[0]  # active sandbox chosen by create
    assert cli.calls[2][0] == ["railway", "sandbox", "destroy"]


def test_session_destroys_on_cli_timeout_124(tmp_path: Path) -> None:
    cli = FakeCLI(responses={"exec": 124})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxTimeout):
        with runner.session(
            checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)
        ) as sandbox:
            sandbox.exec(["true"], timeout_seconds=5)
    assert cli.operations == ["create", "exec", "destroy"]


def test_session_destroys_on_host_timeout_exception(tmp_path: Path) -> None:
    cli = FakeCLI(exceptions={"exec": subprocess.TimeoutExpired(["railway"], 5)})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxTimeout):
        with runner.session(
            checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)
        ) as sandbox:
            sandbox.exec(["true"], timeout_seconds=5)
    assert cli.operations == ["create", "exec", "destroy"]


def test_session_destroys_on_cancellation(tmp_path: Path) -> None:
    cli = FakeCLI(exceptions={"exec": KeyboardInterrupt()})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(KeyboardInterrupt):
        with runner.session(
            checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)
        ) as sandbox:
            sandbox.exec(["true"], timeout_seconds=5)
    assert cli.operations == ["create", "exec", "destroy"]


def test_failed_create_never_destroys_previous_active_sandbox(tmp_path: Path) -> None:
    cli = FakeCLI(responses={"create": 1})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxRunError, match="create failed"):
        with runner.session(checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)):
            pass
    assert cli.operations == ["create"]


def test_cleanup_failure_is_reported_when_no_prior_error(tmp_path: Path) -> None:
    cli = FakeCLI(responses={"destroy": 1})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxCleanupError, match="destroy failed"):
        with runner.session(
            checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)
        ) as sandbox:
            sandbox.exec(["true"], timeout_seconds=5)
    assert cli.operations == ["create", "exec", "destroy"]


def test_error_text_never_echoes_cli_stdout_stderr_or_argv(tmp_path: Path) -> None:
    cli = FakeCLI(responses={"create": 1})
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxRunError) as excinfo:
        with runner.session(checkpoint="sahayak-worker-v1", env_file=_env_file(tmp_path)):
            pass
    message = str(excinfo.value)
    assert "safe output" not in message
    assert "synthetic-secret-stderr" not in message
    assert TOKEN not in message


def test_session_preflight_rejects_bad_env_before_any_cli_call(tmp_path: Path) -> None:
    env_file = _env_file(tmp_path, SAHAYAK_BRIDGE_URL="http://host.docker.internal:8791/v1")
    cli = FakeCLI()
    runner = rs.RailwaySandboxRunner(runner=cli, lock_path=tmp_path / "sandbox.lock")
    with pytest.raises(rs.SandboxConfigError):
        with runner.session(checkpoint="sahayak-worker-v1", env_file=env_file):
            pass
    assert cli.calls == []
