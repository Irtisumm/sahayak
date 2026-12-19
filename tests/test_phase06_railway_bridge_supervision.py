"""Offline security and startup checks for the Railway process supervisor."""

from __future__ import annotations

import importlib.util
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_supervisor() -> ModuleType:
    path = ROOT / "scripts" / "railway_supervisor.py"
    spec = importlib.util.spec_from_file_location("railway_supervisor_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


supervisor = _load_supervisor()


def test_app_never_receives_provider_key_and_uses_local_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "qa-only-provider-secret")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "qa-only-bridge-token")
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "https://evil.invalid/v1")
    app_env = supervisor._child_env("app")
    assert "TOKEN_HARBOR_API_KEY" not in app_env
    assert app_env["LLM_CLOUD_BASE_URL"] == "http://127.0.0.1:8791/v1"
    assert app_env["LLM_CLOUD_API_KEY"] == "qa-only-bridge-token"
    assert "SAHAYAK_BRIDGE_TOKEN" not in app_env
    assert "SAHAYAK_WORKER_PROXY_TOKEN" not in app_env


def test_bridge_holds_provider_key_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "qa-only-provider-secret")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "qa-only-bridge-token")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "qa-only-telegram-secret")
    monkeypatch.setenv("SAHAYAK_WORKER_PROXY_TOKEN", "qa-only-worker-secret")
    bridge_env = supervisor._child_env("bridge")
    assert bridge_env["TOKEN_HARBOR_API_KEY"] == "qa-only-provider-secret"
    assert bridge_env["SAHAYAK_BRIDGE_HOST"] == "127.0.0.1"
    assert bridge_env["SAHAYAK_BRIDGE_VISIBLE_MODEL"] == "sahayak-qwen37-flash"
    assert "TELEGRAM_BOT_TOKEN" not in bridge_env
    assert "SAHAYAK_WORKER_PROXY_TOKEN" not in bridge_env


def test_proxy_uses_distinct_tokens_and_local_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SAHAYAK_WORKER_PROXY_TOKEN", "qa-only-worker-token")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "qa-only-upstream-token")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "qa-only-provider-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "qa-only-telegram-secret")
    proxy_env = supervisor._child_env("proxy")
    assert proxy_env["WORKER_TOKEN"] == "qa-only-worker-token"
    assert proxy_env["UPSTREAM_TOKEN"] == "qa-only-upstream-token"
    assert proxy_env["WORKER_TOKEN"] != proxy_env["UPSTREAM_TOKEN"]
    assert proxy_env["UPSTREAM_HOST"] == "127.0.0.1"
    assert "TOKEN_HARBOR_API_KEY" not in proxy_env
    assert "TELEGRAM_BOT_TOKEN" not in proxy_env
    assert "SAHAYAK_BRIDGE_TOKEN" not in proxy_env
    assert "SAHAYAK_WORKER_PROXY_TOKEN" not in proxy_env


def test_bridge_preflight_requires_absolute_ledger_and_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "qa-only-bridge-token")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "qa-only-provider-key")
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", "relative.json")
    with pytest.raises(RuntimeError, match="absolute persistent path"):
        supervisor._validate_bridge_env()
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(tmp_path / "daily_budget.json"))
    monkeypatch.delenv("TOKEN_HARBOR_API_KEY")
    with pytest.raises(RuntimeError, match="TOKEN_HARBOR_API_KEY"):
        supervisor._validate_bridge_env()


def test_proxy_preflight_refuses_shared_or_missing_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "same-token")
    monkeypatch.setenv("SAHAYAK_WORKER_PROXY_TOKEN", "same-token")
    monkeypatch.setenv("SAHAYAK_PROXY_LISTEN_HOST", "172.30.0.2")
    with pytest.raises(RuntimeError, match="distinct"):
        supervisor._validate_proxy_env()
    monkeypatch.delenv("SAHAYAK_WORKER_PROXY_TOKEN")
    with pytest.raises(RuntimeError, match="distinct"):
        supervisor._validate_proxy_env()


def test_supervisor_rejects_invalid_bool_placeholders_and_shared_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SAHAYAK_BRIDGE_ENABLED", "sometimes")
    with pytest.raises(RuntimeError, match="true or false"):
        supervisor._env_true("SAHAYAK_BRIDGE_ENABLED", default=True)

    monkeypatch.setenv("SAHAYAK_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "real-bridge-token")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "replace-with-provider-key")
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(tmp_path / "daily_budget.json"))
    monkeypatch.delenv("SAHAYAK_DATA_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="TOKEN_HARBOR_API_KEY"):
        supervisor._validate_bridge_env()

    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "real-bridge-token")
    with pytest.raises(RuntimeError, match="must differ"):
        supervisor._validate_bridge_env()

    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "real-provider-key")
    monkeypatch.setenv("SAHAYAK_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(tmp_path.parent / "outside.json"))
    with pytest.raises(RuntimeError, match="stay under SAHAYAK_DATA_ROOT"):
        supervisor._validate_bridge_env()


class _FakeChild:
    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events
        self.returncode: int | None = None
        self.polls = 0
        self.on_poll: Callable[[_FakeChild], None] | None = None

    def poll(self) -> int | None:
        self.polls += 1
        if self.on_poll is not None:
            self.on_poll(self)
        return self.returncode

    def terminate(self) -> None:
        self.events.append(f"{self.name}:terminate")
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.events.append(f"{self.name}:kill")
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int | None:
        self.events.append(f"{self.name}:wait")
        return self.returncode


def _install_fake_children(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    events: list[str],
) -> dict[str, _FakeChild]:
    children: dict[str, _FakeChild] = {}

    def fake_popen(
        argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeChild:
        if any("bridge_serve.py" in str(part) for part in argv):
            name = "bridge"
        elif any("bridge_proxy.py" in str(part) for part in argv):
            name = "proxy"
        else:
            name = "app"
        child = _FakeChild(name, events)
        children[name] = child
        return child

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        supervisor,
        "_wait_tcp",
        lambda host, port, timeout=15.0, stop_check=None: True,
    )
    monkeypatch.setattr(supervisor.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("SAHAYAK_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "bridge-token-value")
    monkeypatch.setenv("TOKEN_HARBOR_API_KEY", "provider-key-value")
    monkeypatch.setenv("SAHAYAK_BRIDGE_LEDGER", str(tmp_path / "daily_budget.json"))
    monkeypatch.delenv("SAHAYAK_DATA_ROOT", raising=False)
    monkeypatch.delenv("SAHAYAK_WORKER_PROXY_ENABLED", raising=False)
    return children


def test_supervisor_propagates_unexpected_child_exit_for_railway_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    children = _install_fake_children(monkeypatch, tmp_path, events=events)
    original_popen = supervisor.subprocess.Popen
    calls = {"n": 0}

    def popen_with_failure(
        argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeChild:
        child = cast(_FakeChild, original_popen(argv, cwd=cwd, env=env))
        if child.name == "app":

            def fail_app(inner: _FakeChild) -> None:
                calls["n"] += 1
                if calls["n"] >= 2:
                    inner.returncode = 7

            child.on_poll = fail_app
        return child

    monkeypatch.setattr(supervisor.subprocess, "Popen", popen_with_failure)
    assert supervisor.main() == 7
    assert children["app"].polls >= 2
    assert "app:wait" in events
    assert "bridge:terminate" in events and "bridge:wait" in events


def test_supervisor_sigterm_stops_app_before_bridge_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    children = _install_fake_children(monkeypatch, tmp_path, events=events)
    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        supervisor.signal,
        "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )
    original_popen = supervisor.subprocess.Popen

    def popen_with_signal(
        argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeChild:
        child = cast(_FakeChild, original_popen(argv, cwd=cwd, env=env))
        if child.name == "app":

            def trigger_stop(inner: _FakeChild) -> None:
                if inner.polls >= 2:
                    handler = handlers.get(signal.SIGTERM)
                    assert callable(handler)
                    handler(signal.SIGTERM, None)

            child.on_poll = trigger_stop
        return child

    monkeypatch.setattr(supervisor.subprocess, "Popen", popen_with_signal)
    assert supervisor.main() == 0
    assert children["app"].returncode == -15
    assert children["bridge"].returncode == -15
    assert events.index("app:terminate") < events.index("bridge:terminate")


def test_supervisor_service_restart_recovers_after_temporary_app_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    children = _install_fake_children(monkeypatch, tmp_path, events=events)
    original_popen = supervisor.subprocess.Popen

    def fail_first_app(
        argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeChild:
        child = cast(_FakeChild, original_popen(argv, cwd=cwd, env=env))
        if child.name == "app":
            child.returncode = 3
        return child

    monkeypatch.setattr(supervisor.subprocess, "Popen", fail_first_app)
    assert supervisor.main() == 3

    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        supervisor.signal,
        "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )
    children.clear()
    events.clear()

    def healthy_app_stops_on_signal(
        argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeChild:
        child = cast(_FakeChild, original_popen(argv, cwd=cwd, env=env))
        if child.name == "app":

            def stop_after_poll(inner: _FakeChild) -> None:
                if inner.polls >= 2:
                    handler = handlers.get(signal.SIGTERM)
                    assert callable(handler)
                    handler(signal.SIGTERM, None)

            child.on_poll = stop_after_poll
        return child

    monkeypatch.setattr(supervisor.subprocess, "Popen", healthy_app_stops_on_signal)
    assert supervisor.main() == 0
    assert "app:wait" in events
