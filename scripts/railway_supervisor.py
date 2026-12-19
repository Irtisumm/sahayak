#!/usr/bin/env python3
"""Supervise the Railway Sahayak service processes with strict secret separation.

The provider key is held only by the local Token Harbor bridge child. The Lite
app never receives it; normal chat calls the budgeted bridge on loopback using
the bridge's bearer token and therefore shares the owner-authorized rolling
ledger. The optional worker proxy binds the container's private Railway address
only, preserving worker/upstream token separation for isolated Sandbox tasks.

Unexpected child exits propagate as a nonzero supervisor exit so Railway's
``restartPolicyType = "ALWAYS"`` restarts the whole service cleanly; SIGTERM
stops the app first (bounded graceful shutdown) and then the auxiliary children.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SCRIPT = ROOT / "benchmarks" / "hermes" / "bridge_serve.py"
BRIDGE_PROXY_SCRIPT = ROOT / "deploy" / "cloud" / "hermes" / "bridge-proxy" / "bridge_proxy.py"
LOCAL_BRIDGE_URL = "http://127.0.0.1:8791/v1"
VISIBLE_MODEL = "sahayak-qwen37-flash"
SHUTDOWN_GRACE_SECONDS = 25.0
_PLACEHOLDER_MARKERS = (
    "replace-with",
    "replace_with",
    "replace-me",
    "replace_me",
    "change-me",
    "changeme",
    "placeholder",
    "your-",
    "todo",
    "example-",
)


def log(message: str) -> None:
    print(f"sahayak-railway-supervisor: {message}", file=sys.stderr, flush=True)


def _is_placeholder(value: str) -> bool:
    compact = "".join(value.split())
    if not compact:
        return True
    if "<" in compact and ">" in compact:
        return True
    lowered = compact.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    return lowered.startswith("xxx")


def _env_true(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    compact = "".join(raw.split())
    if not compact:
        return default
    lowered = compact.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be true or false")


def _wait_tcp(
    host: str,
    port: int,
    timeout: float = 15.0,
    *,
    stop_check: Callable[[], bool] | None = None,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_check is not None and stop_check():
            return False
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return True
        except OSError:
            if stop_check is not None and stop_check():
                return False
            time.sleep(0.1)
    return False


def _private_ip() -> str:
    explicit = os.environ.get("SAHAYAK_PROXY_LISTEN_HOST", "").strip()
    import ipaddress

    if explicit:
        try:
            parsed = ipaddress.ip_address(explicit)
        except ValueError as exc:
            raise RuntimeError(
                "SAHAYAK_PROXY_LISTEN_HOST must be one explicit private IPv4 address"
            ) from exc
        if (
            parsed.version != 4
            or not parsed.is_private
            or parsed.is_loopback
            or parsed.is_link_local
            or parsed.is_unspecified
            or parsed.is_multicast
        ):
            raise RuntimeError(
                "SAHAYAK_PROXY_LISTEN_HOST must be one explicit private IPv4 address"
            )
        return str(parsed)
    hosts = [
        os.environ.get("RAILWAY_PRIVATE_DOMAIN", "").strip(),
        socket.gethostname().strip(),
    ]

    for host in hosts:
        if not host:
            continue
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            continue
        for info in infos:
            if info[0] != socket.AF_INET:
                continue
            address = str(info[4][0])
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError:
                continue
            if (
                parsed.is_private
                and not parsed.is_loopback
                and not parsed.is_link_local
                and not parsed.is_unspecified
            ):
                return address
    return ""


_SECRET_ENV_NAMES = frozenset(
    {
        "TOKEN_HARBOR_API_KEY",
        "LLM_CLOUD_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "MASTER_ENCRYPTION_KEY",
        "JWT_SECRET",
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_WORKER_PROXY_TOKEN",
        "SAHAYAK_BEACON_API_KEY",
        "SAHAYAK_R2_ACCESS_KEY_ID",
        "SAHAYAK_R2_SECRET_ACCESS_KEY",
        "SAHAYAK_R2_ACCESS_KEY",
        "RAILWAY_TOKEN",
        "RAILWAY_API_TOKEN",
    }
)
_SECRET_ENV_PREFIXES = ("AWS_",)

# Each child gets only the secrets it actually needs. A subprocess inheriting
# every service secret is unnecessary credential exposure.
_ALLOWED_CHILD_SECRETS: dict[str, frozenset[str]] = {
    "bridge": frozenset({"TOKEN_HARBOR_API_KEY", "SAHAYAK_BRIDGE_TOKEN"}),
    "proxy": frozenset(),  # receives only mapped WORKER_TOKEN/UPSTREAM_TOKEN
    "app": frozenset(
        {
            "TELEGRAM_BOT_TOKEN",
            "MASTER_ENCRYPTION_KEY",
            "JWT_SECRET",
            "SAHAYAK_BEACON_API_KEY",
            "SAHAYAK_R2_ACCESS_KEY_ID",
            "SAHAYAK_R2_SECRET_ACCESS_KEY",
            # A project-scoped API token is needed only when the Sandbox task
            # runner is explicitly enabled; keep it out of bridge/proxy.
            "RAILWAY_TOKEN",
            "RAILWAY_API_TOKEN",
        }
    ),
}


def _scrub_secrets(env: dict[str, str], allowed: frozenset[str]) -> None:
    for name in list(env):
        upper = name.upper()
        if upper in allowed:
            continue
        if upper in _SECRET_ENV_NAMES or upper.startswith(_SECRET_ENV_PREFIXES):
            env.pop(name, None)


def _child_env(kind: str) -> dict[str, str]:
    if kind not in _ALLOWED_CHILD_SECRETS:
        raise ValueError(f"unknown child kind: {kind}")
    env = dict(os.environ)
    _scrub_secrets(env, _ALLOWED_CHILD_SECRETS[kind])
    if kind == "bridge":
        env["SAHAYAK_BRIDGE_HOST"] = "127.0.0.1"
        env["SAHAYAK_BRIDGE_VISIBLE_MODEL"] = VISIBLE_MODEL
        return env
    if kind == "app":
        # Credential isolation: the Lite runtime can only authenticate to the
        # local budgeted bridge, never directly to Token Harbor, and does not
        # inherit either of the two bridge-side credentials.
        bridge_token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
        env["LLM_CLOUD_BASE_URL"] = LOCAL_BRIDGE_URL
        env["LLM_CLOUD_API_KEY"] = bridge_token
        return env
    if kind == "proxy":
        env["WORKER_TOKEN"] = os.environ.get("SAHAYAK_WORKER_PROXY_TOKEN", "").strip()
        env["UPSTREAM_TOKEN"] = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
        env["UPSTREAM_HOST"] = "127.0.0.1"
        env["UPSTREAM_PORT"] = "8791"
        env["PROXY_LISTEN_PORT"] = "8791"
        return env
    raise ValueError(f"unknown child kind: {kind}")


def _validate_bridge_env() -> None:
    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    raw_ledger = (
        os.environ.get("SAHAYAK_BRIDGE_LEDGER") or os.environ.get("SAHAYAK_TASK_LEDGER") or ""
    )
    ledger = raw_ledger.strip()
    key = os.environ.get("TOKEN_HARBOR_API_KEY", "").strip()
    if _is_placeholder(token):
        raise RuntimeError("SAHAYAK_BRIDGE_TOKEN is required when the bridge is enabled")
    if not ledger or not Path(ledger).is_absolute() or Path(ledger).suffix.lower() != ".json":
        raise RuntimeError("SAHAYAK_BRIDGE_LEDGER must be an absolute persistent path")
    root = os.environ.get("SAHAYAK_DATA_ROOT", "").strip()
    if root:
        root_path = Path(root)
        if not root_path.is_absolute():
            raise RuntimeError("SAHAYAK_DATA_ROOT must be an absolute persistent path")
        try:
            Path(ledger).relative_to(root_path)
        except ValueError:
            raise RuntimeError("SAHAYAK_BRIDGE_LEDGER must stay under SAHAYAK_DATA_ROOT") from None
    if _is_placeholder(key):
        raise RuntimeError("TOKEN_HARBOR_API_KEY is required for the local bridge")
    if token == key:
        raise RuntimeError("SAHAYAK_BRIDGE_TOKEN must differ from TOKEN_HARBOR_API_KEY")


def _validate_proxy_env() -> str:
    worker = os.environ.get("SAHAYAK_WORKER_PROXY_TOKEN", "").strip()
    upstream = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    if _is_placeholder(worker) or _is_placeholder(upstream) or worker == upstream:
        raise RuntimeError(
            "worker proxy requires distinct non-placeholder "
            "SAHAYAK_WORKER_PROXY_TOKEN and SAHAYAK_BRIDGE_TOKEN"
        )
    address = _private_ip()
    if not address:
        raise RuntimeError("worker proxy enabled but no private Railway address resolved")
    return address


def _exit_code(returncode: int | None) -> int:
    if returncode is None or returncode == 0:
        return 1
    if 1 <= returncode <= 255:
        return returncode
    return 1


def _terminate(children: list[tuple[str, subprocess.Popen[bytes]]]) -> None:
    """Stop children in the given priority order with one shared bounded grace."""
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS
    for _name, child in children:
        if child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass
        remaining = max(0.0, deadline - time.monotonic())
        try:
            child.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except OSError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def main() -> int:
    stop = False

    def handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    children: list[tuple[str, subprocess.Popen[bytes]]] = []
    try:
        bridge_on = _env_true("SAHAYAK_BRIDGE_ENABLED", default=True)
        proxy_on = _env_true("SAHAYAK_WORKER_PROXY_ENABLED", default=False)
        if proxy_on and not bridge_on:
            raise RuntimeError("worker proxy requires SAHAYAK_BRIDGE_ENABLED=true")
        if bridge_on:
            _validate_bridge_env()
            if stop:
                return 0
            bridge = subprocess.Popen(
                [sys.executable, str(BRIDGE_SCRIPT)],
                cwd=str(ROOT),
                env=_child_env("bridge"),
            )
            children.append(("bridge", bridge))
            if not _wait_tcp("127.0.0.1", 8791, stop_check=lambda: stop):
                if stop:
                    return 0
                if bridge.poll() is not None:
                    log("Token Harbor bridge exited during startup")
                    return _exit_code(bridge.returncode)
                raise RuntimeError("Token Harbor bridge did not open loopback port 8791")
        if proxy_on:
            proxy_address = _validate_proxy_env()
            if stop:
                return 0
            proxy_env = _child_env("proxy")
            proxy_env["PROXY_LISTEN_HOST"] = proxy_address
            proxy = subprocess.Popen(
                [sys.executable, str(BRIDGE_PROXY_SCRIPT)],
                cwd=str(ROOT),
                env=proxy_env,
            )
            children.append(("proxy", proxy))
            if not _wait_tcp(proxy_address, 8791, stop_check=lambda: stop):
                if stop:
                    return 0
                if proxy.poll() is not None:
                    log("worker bridge proxy exited during startup")
                    return _exit_code(proxy.returncode)
                raise RuntimeError("worker bridge proxy did not open its private address")
        if stop:
            return 0
        app = subprocess.Popen(
            [sys.executable, "-m", "apps.run_lite"],
            cwd=str(ROOT),
            env=_child_env("app"),
        )
        children.append(("app", app))
        while not stop:
            if app.poll() is not None:
                log("Lite runtime exited unexpectedly; requesting service restart")
                return _exit_code(app.returncode)
            for name, child in children:
                if name != "app" and child.poll() is not None:
                    log(f"auxiliary process exited unexpectedly: {name}")
                    return _exit_code(child.returncode)
            time.sleep(0.5)
        return 0
    finally:
        # Reverse order: app (graceful DB/WAL shutdown) first, then auxiliaries.
        _terminate(list(reversed(children)))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        log(str(exc))
        raise SystemExit(2) from exc
