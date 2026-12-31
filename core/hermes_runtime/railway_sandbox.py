"""Locally testable Railway Sandbox runner/harness using only verified CLI flags.

Verified against ``@railway/cli 5.88.0`` help:
  * ``sandbox create``: --checkpoint, --idle-timeout-minutes, --env-file,
    --private-network, --project, --environment. It remembers the sandbox as
    the ACTIVE sandbox.
  * ``sandbox exec``: --id, --timeout, --project, --environment, and
    ``-- <command...>``. Defaults to the active sandbox unless --id is given.
  * ``sandbox destroy``: --id, --project, --environment. Defaults to active.
  * ``sandbox checkpoint create``: positional NAME, --id, --project, --environment.

NOT used: ``sandbox template build``. Authenticated testing showed template
builds fail even for ``echo hello`` (status FAILED, no error detail). The
checkpoint workflow (create sandbox -> capture checkpoint -> destroy -> boot
from checkpoint) is the verified path.

This module intentionally fails closed on anything not verified:
  * no image/bind-mount/volume flags (CLI exposes none);
  * the bootstrap env file is allow-listed, required to hold the scoped worker
    token/bridge URL/model, and may never contain provider credentials;
  * provider keys are stripped from the Railway CLI subprocess environment;
  * tokens are never placed in CLI argv (bootstrap values travel via --env-file);
  * a session destroys its sandbox on normal exit, timeout, cancellation and
    exception; a failed create never destroys the caller's previous active
    sandbox;
  * create/exec/destroy output is never echoed in error messages;
  * access to the active-sandbox CLI state is serialized by an optional lock.

Limitations that require authenticated verification before live use:
  * The CLI gives no persistent host-volume mount. Learned skills/results must
    be shipped into/out of the Sandbox explicitly (e.g. base64/tar over exec),
    not bind-mounted from the Railway volume.
  * The checkpoint must already contain the worker image/harness (built by the
    owner in a build Sandbox).
  * Worker->bridge communication requires the sandbox to join the environment
    private network (``--private-network``) and a deployed bridge-proxy service
    reachable at a private/``.railway.internal`` URL.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

SANDBOX_MODEL = "sahayak-qwen37-flash"
MAX_IDLE_TIMEOUT_MINUTES = 24 * 60
MIN_WORKER_TOKEN_LENGTH = 16
MAX_WORKER_OUTPUT_TOKENS = 16_384

_CHECKPOINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

_PLACEHOLDER_MARKERS = (
    "replace-with",
    "replace_me",
    "change-me",
    "changeme",
    "placeholder",
    "your-",
    "todo",
    "example-",
    "xxx",
)

# Verified option sets per CLI command. Tests assert generated argv uses no
# option outside these sets.
CREATE_OPTIONS = frozenset(
    {
        "--checkpoint",
        "--idle-timeout-minutes",
        "--env-file",
        "--private-network",
        "--project",
        "--environment",
        "--json",
    }
)
EXEC_OPTIONS = frozenset({"--id", "--timeout", "--project", "--environment"})
DESTROY_OPTIONS = frozenset({"--id", "--project", "--environment"})
CHECKPOINT_CREATE_OPTIONS = frozenset({"--id", "--project", "--environment"})

# Strict bootstrap contract for the worker Sandbox. Provider/upstream secrets
# are forbidden; only the scoped worker token and communication config enter.
_ALLOWED_ENV_KEYS = frozenset(
    {
        "SAHAYAK_BRIDGE_URL",
        "SAHAYAK_BRIDGE_MODEL",
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_BRIDGE_MAX_OUTPUT",
        "SAHAYAK_TASK_RESULTS_DIR",
        "SAHAYAK_TASK_SKILLS_DIR",
        "SAHAYAK_TASK_RUN_ID",
        "SAHAYAK_TASK_SELECTION_ID",
        "SAHAYAK_TASK_PROVIDER_VERSION",
        "SAHAYAK_TASK_PROVIDER_CONFIG_HASH",
        "SAHAYAK_TASK_PROMPT_B64",
        "SAHAYAK_TASK_SKILLS_B64",
        "SAHAYAK_TASK_SEED_B64",
        "SAHAYAK_TASK_TIMEOUT",
        "SAHAYAK_TASK_DRY_RUN",
        "SAHAYAK_WORKER_PIDS_LIMIT",
        "SAHAYAK_WORKER_UNATTENDED",
        "SAHAYAK_WORKER_MAX_TURNS",
        "SAHAYAK_RESEARCH_PROXY_URL",
    }
)
_REQUIRED_ENV_KEYS = (
    "SAHAYAK_BRIDGE_URL",
    "SAHAYAK_BRIDGE_MODEL",
    "SAHAYAK_BRIDGE_TOKEN",
)
_FORBIDDEN_CLI_ENV_EXACT = frozenset(
    {
        "TOKEN_HARBOR_API_KEY",
        "LLM_CLOUD_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "MASTER_ENCRYPTION_KEY",
        "TELEGRAM_BOT_TOKEN",
        "JWT_SECRET",
        "UPSTREAM_TOKEN",
        "WORKER_TOKEN",
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_WORKER_PROXY_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    }
)
_FORBIDDEN_CLI_ENV_PREFIXES = (
    "TOKEN_HARBOR_",
    "LLM_CLOUD_",
    "OPENAI_",
    "GEMINI_",
    "OPENROUTER_",
    "ANTHROPIC_",
    "SAHAYAK_R2_",
    "AWS_",
)
_RAILWAY_AUTH_ENV = frozenset({"RAILWAY_TOKEN", "RAILWAY_API_TOKEN"})
_FORBIDDEN_CLI_ENV_SUFFIXES = ("_API_KEY", "_SECRET", "_SECRET_KEY", "_PASSWORD", "_PASSWD")


class SandboxError(RuntimeError):
    """Base error; messages must never contain credentials or provider output."""


class SandboxConfigError(SandboxError, ValueError):
    """Unsafe or unverified local configuration; fail closed before any CLI call."""


class SandboxRunError(SandboxError):
    """Railway CLI returned a failure (return code only, no stdout/stderr)."""


class SandboxTimeout(SandboxRunError):
    """The CLI-reported deadline (exit 124) or host guard fired."""


class SandboxCleanupError(SandboxError):
    """Sandbox destroy did not succeed."""


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    if not lowered:
        return True
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    return "<" in lowered and ">" in lowered


def validate_checkpoint_name(name: str) -> str:
    """Require a non-placeholder checkpoint name; 64-hex is reserved by Railway."""
    if not isinstance(name, str):
        raise SandboxConfigError("sandbox checkpoint name must be a string")
    cleaned = name.strip()
    if not cleaned:
        raise SandboxConfigError("sandbox checkpoint name is required")
    if _HEX64_RE.fullmatch(cleaned):
        raise SandboxConfigError("64-character hex names are reserved for template hashes")
    if not _CHECKPOINT_RE.fullmatch(cleaned):
        raise SandboxConfigError(
            "sandbox checkpoint name must match [A-Za-z0-9][A-Za-z0-9._-]{0,62}"
        )
    if _is_placeholder(cleaned):
        raise SandboxConfigError("sandbox checkpoint name looks like a placeholder")
    return cleaned


def validate_bridge_url(value: str) -> str:
    """Require one credential-free /v1 URL on Railway-private networking only."""
    if not isinstance(value, str) or not value.strip():
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL is required")
    cleaned = value.strip()
    try:
        split = urlsplit(cleaned)
    except ValueError as exc:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL is malformed") from exc
    if split.scheme not in {"http", "https"}:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL must use http or https")
    if split.username or split.password:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL must not contain credentials")
    if split.query or split.fragment:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL must not contain query/fragment")
    if split.path.rstrip("/") != "/v1":
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL path must be /v1")
    host = (split.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL host is required")
    if host in {"localhost", "host.docker.internal", "0.0.0.0", "::", "::1"}:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL must not rely on loopback or host-gateway")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if not host.endswith(".railway.internal"):
            raise SandboxConfigError(
                "SAHAYAK_BRIDGE_URL host must be a private IP or *.railway.internal"
            ) from None
    else:
        if (
            literal.is_loopback
            or literal.is_unspecified
            or literal.is_multicast
            or literal.is_link_local
            or not literal.is_private
        ):
            raise SandboxConfigError("SAHAYAK_BRIDGE_URL must be one explicit private-network IP")
    try:
        port = split.port
    except ValueError as exc:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL port is invalid") from exc
    if port is not None and not 1 <= port <= 65535:
        raise SandboxConfigError("SAHAYAK_BRIDGE_URL port is out of range")
    return cleaned


def validate_research_proxy_url(value: str) -> str:
    """Require the controlled research proxy on Railway private networking only.

    The worker routes public web traffic (python fetches and, via
    browser.chromium_args, Chromium) through this one proxy while private
    traffic (the bridge) stays direct via NO_PROXY. Only an explicit
    credential-free http://<name>.railway.internal:3128 endpoint is accepted;
    loopback, host-gateway, arbitrary ports and paths are refused.
    """
    if not isinstance(value, str) or not value.strip():
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL is required")
    cleaned = value.strip()
    try:
        split = urlsplit(cleaned)
    except ValueError as exc:
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL is malformed") from exc
    if split.scheme != "http":
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL must use http")
    if split.username or split.password:
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL must not contain credentials")
    if split.query or split.fragment or split.path not in ("", "/"):
        raise SandboxConfigError(
            "SAHAYAK_RESEARCH_PROXY_URL must not contain a path/query/fragment"
        )
    host = (split.hostname or "").strip().lower().rstrip(".")
    if not host.endswith(".railway.internal"):
        raise SandboxConfigError(
            "SAHAYAK_RESEARCH_PROXY_URL host must be a *.railway.internal private host"
        )
    try:
        port = split.port
    except ValueError as exc:
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL port is invalid") from exc
    if port != 3128:
        raise SandboxConfigError("SAHAYAK_RESEARCH_PROXY_URL must use port 3128")
    return f"http://{host}:3128"


def validate_bootstrap_env(env: Mapping[str, str]) -> dict[str, str]:
    """Validate the worker Sandbox env-file mapping before it reaches Railway."""
    if not isinstance(env, Mapping):
        raise SandboxConfigError("bootstrap env must be a mapping")
    cleaned: dict[str, str] = {}
    for raw_key, raw_value in env.items():
        if not isinstance(raw_key, str) or not _ENV_KEY_RE.fullmatch(raw_key):
            raise SandboxConfigError("bootstrap env contains an invalid variable name")
        if raw_key not in _ALLOWED_ENV_KEYS:
            raise SandboxConfigError(
                f"bootstrap env key {raw_key!r} is not allowed in a worker Sandbox"
            )
        if not isinstance(raw_value, str):
            raise SandboxConfigError(f"bootstrap env value for {raw_key!r} must be a string")
        value = raw_value.strip()
        if not value:
            raise SandboxConfigError(f"bootstrap env value for {raw_key!r} is empty")
        if raw_key not in {
            "SAHAYAK_TASK_PROMPT_B64",
            "SAHAYAK_TASK_SKILLS_B64",
            "SAHAYAK_TASK_SEED_B64",
        } and _is_placeholder(value):
            raise SandboxConfigError(f"bootstrap env value for {raw_key!r} is still a placeholder")
        cleaned[raw_key] = value

    for required in _REQUIRED_ENV_KEYS:
        if required not in cleaned:
            raise SandboxConfigError(f"bootstrap env is missing required key {required}")

    if "SAHAYAK_WORKER_PIDS_LIMIT" in cleaned:
        raw_limit = cleaned["SAHAYAK_WORKER_PIDS_LIMIT"]
        try:
            limit_value = int(raw_limit)
        except ValueError as exc:
            raise SandboxConfigError("SAHAYAK_WORKER_PIDS_LIMIT must be an integer") from exc
        if not 128 <= limit_value <= 1024:
            raise SandboxConfigError("SAHAYAK_WORKER_PIDS_LIMIT must be 128..1024")
    if "SAHAYAK_WORKER_UNATTENDED" in cleaned and cleaned[
        "SAHAYAK_WORKER_UNATTENDED"
    ].lower() not in {"1", "true", "yes", "on"}:
        raise SandboxConfigError("SAHAYAK_WORKER_UNATTENDED must be a truthy flag")
    if "SAHAYAK_WORKER_MAX_TURNS" in cleaned:
        try:
            turns_value = int(cleaned["SAHAYAK_WORKER_MAX_TURNS"])
        except ValueError as exc:
            raise SandboxConfigError("SAHAYAK_WORKER_MAX_TURNS must be an integer") from exc
        if not 16 <= turns_value <= 240:
            raise SandboxConfigError("SAHAYAK_WORKER_MAX_TURNS must be 16..240")

    cleaned["SAHAYAK_BRIDGE_URL"] = validate_bridge_url(cleaned["SAHAYAK_BRIDGE_URL"])
    model = cleaned["SAHAYAK_BRIDGE_MODEL"]
    if model != SANDBOX_MODEL:
        raise SandboxConfigError(
            f"SAHAYAK_BRIDGE_MODEL must be the single visible model {SANDBOX_MODEL!r}"
        )
    token = cleaned["SAHAYAK_BRIDGE_TOKEN"]
    if len(token) < MIN_WORKER_TOKEN_LENGTH:
        raise SandboxConfigError(
            f"SAHAYAK_BRIDGE_TOKEN must be at least {MIN_WORKER_TOKEN_LENGTH} characters"
        )
    if "SAHAYAK_BRIDGE_MAX_OUTPUT" in cleaned:
        try:
            max_out = int(cleaned["SAHAYAK_BRIDGE_MAX_OUTPUT"])
        except ValueError as exc:
            raise SandboxConfigError("SAHAYAK_BRIDGE_MAX_OUTPUT must be an integer") from exc
        # 16k studio ceiling: Bengali tool arguments tokenize poorly and an
        # 8192-token answer cut a large write_file action off mid-JSON.
        if not 1 <= max_out <= MAX_WORKER_OUTPUT_TOKENS:
            raise SandboxConfigError(
                f"SAHAYAK_BRIDGE_MAX_OUTPUT must be 1..{MAX_WORKER_OUTPUT_TOKENS}"
            )
    for path_key in ("SAHAYAK_TASK_RESULTS_DIR", "SAHAYAK_TASK_SKILLS_DIR"):
        if path_key in cleaned and not cleaned[path_key].startswith("/"):
            raise SandboxConfigError(f"{path_key} must be an absolute Sandbox path")
    if "SAHAYAK_TASK_PROMPT_B64" in cleaned:
        encoded_prompt = cleaned["SAHAYAK_TASK_PROMPT_B64"]
        if len(encoded_prompt) > 200_000:
            raise SandboxConfigError("Sandbox task prompt is too large")
        import base64

        try:
            decoded = base64.b64decode(encoded_prompt, validate=True)
        except (ValueError, TypeError) as exc:
            raise SandboxConfigError("Sandbox task prompt is invalid base64") from exc
        if not decoded or len(decoded) > 128 * 1024:
            raise SandboxConfigError("Sandbox task prompt size is invalid")
    if "SAHAYAK_TASK_SKILLS_B64" in cleaned:
        encoded_skills = cleaned["SAHAYAK_TASK_SKILLS_B64"]
        if len(encoded_skills) > 4_000_000:
            raise SandboxConfigError("Sandbox skills archive is too large")
        import base64

        try:
            base64.b64decode(encoded_skills, validate=True)
        except (ValueError, TypeError) as exc:
            raise SandboxConfigError("Sandbox skills archive is invalid base64") from exc
    if "SAHAYAK_TASK_SEED_B64" in cleaned:
        encoded_seed = cleaned["SAHAYAK_TASK_SEED_B64"]
        if len(encoded_seed) > 4_000_000:
            raise SandboxConfigError("Sandbox checkpoint seed archive is too large")
        import base64

        try:
            base64.b64decode(encoded_seed, validate=True)
        except (ValueError, TypeError) as exc:
            raise SandboxConfigError("Sandbox checkpoint seed archive is invalid base64") from exc
    snapshot_keys = {
        "SAHAYAK_TASK_SELECTION_ID",
        "SAHAYAK_TASK_PROVIDER_VERSION",
        "SAHAYAK_TASK_PROVIDER_CONFIG_HASH",
    }
    present_snapshot_keys = snapshot_keys.intersection(cleaned)
    if present_snapshot_keys and present_snapshot_keys != snapshot_keys:
        raise SandboxConfigError("provider snapshot bootstrap values must be supplied together")
    if present_snapshot_keys:
        provider_id = cleaned["SAHAYAK_TASK_SELECTION_ID"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", provider_id):
            raise SandboxConfigError("SAHAYAK_TASK_SELECTION_ID is invalid")
        try:
            provider_version = int(cleaned["SAHAYAK_TASK_PROVIDER_VERSION"])
        except ValueError as exc:
            raise SandboxConfigError("SAHAYAK_TASK_PROVIDER_VERSION must be positive") from exc
        if provider_version < 1:
            raise SandboxConfigError("SAHAYAK_TASK_PROVIDER_VERSION must be positive")
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned["SAHAYAK_TASK_PROVIDER_CONFIG_HASH"]):
            raise SandboxConfigError("SAHAYAK_TASK_PROVIDER_CONFIG_HASH must be lowercase SHA-256")
    if "SAHAYAK_TASK_TIMEOUT" in cleaned:
        try:
            task_timeout = int(cleaned["SAHAYAK_TASK_TIMEOUT"])
        except ValueError as exc:
            raise SandboxConfigError("SAHAYAK_TASK_TIMEOUT must be an integer") from exc
        if not 1 <= task_timeout <= 3600:
            raise SandboxConfigError("SAHAYAK_TASK_TIMEOUT must be 1..3600")
    if "SAHAYAK_TASK_DRY_RUN" in cleaned:
        if cleaned["SAHAYAK_TASK_DRY_RUN"].lower() not in {"0", "1", "true", "false"}:
            raise SandboxConfigError("SAHAYAK_TASK_DRY_RUN must be true/false or 0/1")
    if "SAHAYAK_RESEARCH_PROXY_URL" in cleaned:
        cleaned["SAHAYAK_RESEARCH_PROXY_URL"] = validate_research_proxy_url(
            cleaned["SAHAYAK_RESEARCH_PROXY_URL"]
        )
    return cleaned


def parse_bootstrap_env_file(path: Path | str) -> dict[str, str]:
    """Read and validate one owner-provided env-file (never logs values)."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise SandboxConfigError("bootstrap env-file path must be absolute")
    if candidate.is_symlink():
        raise SandboxConfigError("bootstrap env-file must not be a symlink")
    if not candidate.is_file():
        raise SandboxConfigError("bootstrap env-file does not exist")
    if os.name != "nt" and (candidate.stat().st_mode & 0o077) != 0:
        raise SandboxConfigError("bootstrap env-file must not be group/world accessible")
    raw_lines = candidate.read_text(encoding="utf-8").splitlines()
    env: dict[str, str] = {}
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            raise SandboxConfigError("bootstrap env-file contains a malformed line")
        key = key.strip()
        if key in env:
            raise SandboxConfigError(f"bootstrap env-file contains duplicate key {key!r}")
        env[key] = value.strip()
    return validate_bootstrap_env(env)


def sanitized_cli_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for the Railway CLI child: keep Railway auth, drop app secrets."""
    source = dict(os.environ if base is None else base)
    clean: dict[str, str] = {}
    for name, value in source.items():
        upper = name.upper()
        if name in _RAILWAY_AUTH_ENV:
            clean[name] = value
            continue
        if upper in _FORBIDDEN_CLI_ENV_EXACT:
            continue
        if any(upper.startswith(prefix) for prefix in _FORBIDDEN_CLI_ENV_PREFIXES):
            continue
        if any(upper.endswith(suffix) for suffix in _FORBIDDEN_CLI_ENV_SUFFIXES):
            continue
        clean[name] = value
    return clean


def _append_scope(argv: list[str], *, project: str | None, environment: str | None) -> list[str]:
    if project is not None:
        project = project.strip()
        if not project:
            raise SandboxConfigError("project id/name must not be empty when provided")
        argv += ["--project", project]
    if environment is not None:
        environment = environment.strip()
        if not environment:
            raise SandboxConfigError("environment id/name must not be empty when provided")
        argv += ["--environment", environment]
    return argv


def parse_sandbox_id(stdout: str) -> str | None:
    """Extract the created Sandbox id from ``sandbox create --json`` output."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        for key in ("id", "sandboxId", "sandbox_id"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            found = parse_sandbox_id(json.dumps(value)) if isinstance(value, dict) else None
            if found:
                return found
    match = re.search(r"\b(sbx_[A-Za-z0-9_-]+)\b", text)
    return match.group(1) if match else None


def create_argv(
    *,
    checkpoint: str,
    env_file: Path | str,
    idle_timeout_minutes: int = 30,
    private_network: bool = True,
    project: str | None = None,
    environment: str | None = None,
    executable: str = "railway",
) -> list[str]:
    """Build ``railway sandbox create --checkpoint ...`` using verified flags only."""
    checkpoint = validate_checkpoint_name(checkpoint)
    env_path = Path(env_file).expanduser()
    if not env_path.is_absolute():
        raise SandboxConfigError("bootstrap env-file path must be absolute")
    try:
        idle = int(idle_timeout_minutes)
    except (TypeError, ValueError) as exc:
        raise SandboxConfigError("idle timeout must be an integer") from exc
    if not 1 <= idle <= MAX_IDLE_TIMEOUT_MINUTES:
        raise SandboxConfigError(f"idle timeout must be 1..{MAX_IDLE_TIMEOUT_MINUTES} minutes")
    argv = [
        executable,
        "sandbox",
        "create",
        "--checkpoint",
        checkpoint,
        "--idle-timeout-minutes",
        str(idle),
        "--env-file",
        str(env_path),
        "--json",
    ]
    if private_network:
        argv.append("--private-network")
    return _append_scope(argv, project=project, environment=environment)


def exec_argv(
    command: Sequence[str],
    *,
    timeout_seconds: int,
    sandbox_id: str | None = None,
    project: str | None = None,
    environment: str | None = None,
    executable: str = "railway",
) -> list[str]:
    """Build ``railway sandbox exec --timeout N -- <argv...>`` (verified flags)."""
    if isinstance(command, (str, bytes)) or not command:
        raise SandboxConfigError("sandbox exec requires a non-empty argv list")
    args: list[str] = []
    for item in command:
        if not isinstance(item, str) or item == "":
            raise SandboxConfigError("sandbox exec argv entries must be non-empty strings")
        args.append(item)
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        raise SandboxConfigError("sandbox exec timeout must be an integer number of seconds")
    if timeout_seconds < 1:
        raise SandboxConfigError("sandbox exec timeout must be >= 1 second")
    argv = [executable, "sandbox", "exec"]
    if sandbox_id is not None:
        if not sandbox_id.strip():
            raise SandboxConfigError("sandbox id must not be empty when provided")
        argv += ["--id", sandbox_id.strip()]
    argv += ["--timeout", str(timeout_seconds)]
    argv = _append_scope(argv, project=project, environment=environment)
    argv += ["--", *args]
    return argv


def destroy_argv(
    *,
    sandbox_id: str | None = None,
    project: str | None = None,
    environment: str | None = None,
    executable: str = "railway",
) -> list[str]:
    """Build ``railway sandbox destroy [--id ID]`` (active sandbox default)."""
    argv = [executable, "sandbox", "destroy"]
    if sandbox_id is not None:
        if not sandbox_id.strip():
            raise SandboxConfigError("sandbox id must not be empty when provided")
        argv += ["--id", sandbox_id.strip()]
    return _append_scope(argv, project=project, environment=environment)


def checkpoint_create_argv(
    name: str,
    *,
    sandbox_id: str | None = None,
    project: str | None = None,
    environment: str | None = None,
    executable: str = "railway",
) -> list[str]:
    """Build ``railway sandbox checkpoint create NAME [--id ID]``."""
    name = validate_checkpoint_name(name)
    argv = [executable, "sandbox", "checkpoint", "create", name]
    if sandbox_id is not None:
        if not sandbox_id.strip():
            raise SandboxConfigError("sandbox id must not be empty when provided")
        argv += ["--id", sandbox_id.strip()]
    return _append_scope(argv, project=project, environment=environment)


@contextlib.contextmanager
def _file_lock(path: Path | None, *, timeout_seconds: float = 30.0) -> Iterator[None]:
    """Serialize create->exec->destroy because the CLI tracks one active sandbox."""
    if path is None:
        yield
        return
    lock_path = Path(path).expanduser()
    if not lock_path.is_absolute():
        raise SandboxConfigError("sandbox lock path must be absolute")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    deadline = time.monotonic() + float(timeout_seconds)
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise SandboxRunError("sandbox active-state lock timed out") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(  # type: ignore[attr-defined]
                        handle.fileno(),
                        fcntl.LOCK_EX | fcntl.LOCK_NB,  # type: ignore[attr-defined]
                    )
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise SandboxRunError("sandbox active-state lock timed out") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
    finally:
        handle.close()


Runner = Callable[..., subprocess.CompletedProcess[Any]]


@dataclass
class RailwaySandboxRunner:
    """Create/exec/destroy ephemeral Railway Sandboxes with verify-only CLI flags."""

    executable: str = "railway"
    runner: Runner = subprocess.run
    project: str | None = None
    environment: str | None = None
    create_timeout: float = 120.0
    destroy_timeout: float = 60.0
    host_timeout_grace: float = 15.0
    lock_path: Path | None = None
    lock_timeout: float = 30.0

    def _invoke(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        operation: str,
    ) -> subprocess.CompletedProcess[Any]:
        try:
            return self.runner(
                list(argv),
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=sanitized_cli_env(),
                shell=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise SandboxTimeout(f"{operation} timed out") from exc
        except OSError as exc:
            raise SandboxRunError(f"{operation} could not start: {type(exc).__name__}") from exc

    def session(
        self,
        *,
        checkpoint: str,
        env_file: Path | str,
        idle_timeout_minutes: int = 30,
        private_network: bool = True,
        sandbox_id: str | None = None,
    ) -> SandboxSession:
        return SandboxSession(
            runner=self,
            checkpoint=checkpoint,
            env_file=Path(env_file).expanduser(),
            idle_timeout_minutes=idle_timeout_minutes,
            private_network=private_network,
            sandbox_id=sandbox_id,
        )

    def run_once(
        self,
        *,
        checkpoint: str,
        env_file: Path | str,
        command: Sequence[str],
        timeout_seconds: int,
        idle_timeout_minutes: int = 30,
        private_network: bool = True,
        sandbox_id: str | None = None,
    ) -> str:
        with self.session(
            checkpoint=checkpoint,
            env_file=env_file,
            idle_timeout_minutes=idle_timeout_minutes,
            private_network=private_network,
            sandbox_id=sandbox_id,
        ) as sandbox:
            return sandbox.exec(command, timeout_seconds=timeout_seconds)


@dataclass
class SandboxSession:
    """One active-sandbox lifecycle with guaranteed destroy in ``__exit__``."""

    runner: RailwaySandboxRunner
    checkpoint: str
    env_file: Path
    idle_timeout_minutes: int
    private_network: bool
    sandbox_id: str | None
    created: bool = field(default=False, init=False)
    _lock: Any = field(default=None, init=False, repr=False)

    def __enter__(self) -> SandboxSession:
        # Validate everything locally BEFORE invoking the CLI.
        checkpoint = validate_checkpoint_name(self.checkpoint)
        parse_bootstrap_env_file(self.env_file)
        create_argv(
            checkpoint=checkpoint,
            env_file=self.env_file,
            idle_timeout_minutes=self.idle_timeout_minutes,
            private_network=self.private_network,
            project=self.runner.project,
            environment=self.runner.environment,
            executable=self.runner.executable,
        )
        lock_cm = _file_lock(self.runner.lock_path, timeout_seconds=self.runner.lock_timeout)
        lock_cm.__enter__()
        self._lock = lock_cm
        try:
            proc = self.runner._invoke(
                create_argv(
                    checkpoint=checkpoint,
                    env_file=self.env_file,
                    idle_timeout_minutes=self.idle_timeout_minutes,
                    private_network=self.private_network,
                    project=self.runner.project,
                    environment=self.runner.environment,
                    executable=self.runner.executable,
                ),
                timeout=self.runner.create_timeout,
                operation="sandbox create",
            )
            if proc.returncode != 0:
                raise SandboxRunError(f"sandbox create failed (rc={proc.returncode})")
            self.created = True
            created_id = parse_sandbox_id(getattr(proc, "stdout", "") or "")
            if created_id:
                self.sandbox_id = created_id
        except BaseException:
            # A failed/timed-out create must never destroy whichever sandbox was
            # previously active: ownership of the active slot is not proven.
            self._release_lock()
            raise
        return self

    def exec(
        self, command: Sequence[str], *, timeout_seconds: int, allow_nonzero: bool = False
    ) -> str:
        if not self.created:
            raise SandboxConfigError("sandbox session is not active")
        argv = exec_argv(
            command,
            timeout_seconds=timeout_seconds,
            sandbox_id=self.sandbox_id,
            project=self.runner.project,
            environment=self.runner.environment,
            executable=self.runner.executable,
        )
        # CLI enforces --timeout and exits 124; the host guard catches a wedged
        # CLI process. Cleanup still runs in __exit__.
        host_timeout = float(timeout_seconds) + float(self.runner.host_timeout_grace)
        proc = self.runner._invoke(argv, timeout=host_timeout, operation="sandbox exec")
        if proc.returncode == 124:
            raise SandboxTimeout("sandbox exec timed out (cli exit 124)")
        if proc.returncode != 0 and not allow_nonzero:
            raise SandboxRunError(f"sandbox exec failed (rc={proc.returncode})")
        stdout = getattr(proc, "stdout", "") or ""
        return stdout if isinstance(stdout, str) else str(stdout)

    def _destroy(self) -> SandboxCleanupError | None:
        if not self.created:
            return None
        try:
            proc = self.runner._invoke(
                destroy_argv(
                    sandbox_id=self.sandbox_id,
                    project=self.runner.project,
                    environment=self.runner.environment,
                    executable=self.runner.executable,
                ),
                timeout=self.runner.destroy_timeout,
                operation="sandbox destroy",
            )
            if proc.returncode != 0:
                return SandboxCleanupError(f"sandbox destroy failed (rc={proc.returncode})")
            return None
        except SandboxError as exc:
            if isinstance(exc, SandboxTimeout):
                return SandboxCleanupError("sandbox destroy timed out")
            return SandboxCleanupError("sandbox destroy failed")
        finally:
            self.created = False

    def _release_lock(self) -> None:
        if self._lock is not None:
            lock_cm = self._lock
            self._lock = None
            lock_cm.__exit__(None, None, None)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        cleanup_error = self._destroy()
        self._release_lock()
        if cleanup_error is not None:
            if exc is not None:
                if hasattr(exc, "add_note"):
                    exc.add_note(str(cleanup_error))
            else:
                raise cleanup_error
        return False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run one command inside an ephemeral Railway Sandbox checkpoint."
    )
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--timeout", required=True, type=int, help="exec timeout in seconds")
    parser.add_argument("--idle-timeout-minutes", type=int, default=30)
    parser.add_argument("--no-private-network", action="store_true")
    parser.add_argument("--project", default=None)
    parser.add_argument("--environment", default=None)
    parser.add_argument("--railway-exe", default=os.environ.get("RAILWAY_CLI", "railway"))
    parser.add_argument("--lock-path", type=Path, default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("command is required after --")
    lock_path = args.lock_path
    if lock_path is None:
        lock_path = Path(tempfile.gettempdir()) / "sahayak-railway-sandbox.lock"
    runner = RailwaySandboxRunner(
        executable=args.railway_exe,
        project=args.project,
        environment=args.environment,
        lock_path=lock_path,
    )
    try:
        # Output is intentionally not printed to service logs: task output can
        # contain private material. Callers needing artifacts must export them
        # through an explicit, bounded channel.
        runner.run_once(
            checkpoint=args.checkpoint,
            env_file=args.env_file,
            command=command,
            timeout_seconds=args.timeout,
            idle_timeout_minutes=args.idle_timeout_minutes,
            private_network=not args.no_private_network,
        )
    except SandboxTimeout:
        print("sahayak-sandbox: command timed out", file=sys.stderr)
        return 124
    except SandboxError as exc:
        print(f"sahayak-sandbox: {exc}", file=sys.stderr)
        return 2
    print("sahayak-sandbox: command completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
