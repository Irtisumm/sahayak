"""Offline Phase 6 bridge-listener and disposable-worker configuration gates."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner: Any = _load(
    "sahayak_phase06_acceptance_runner",
    ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py",
)
bridge: Any = _load("sahayak_phase06_bridge", ROOT / "benchmarks" / "hermes" / "bridge_serve.py")


def test_bridge_listener_defaults_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAHAYAK_BRIDGE_HOST", raising=False)
    assert bridge.bridge_host_from_env() == "127.0.0.1"


def test_bridge_listener_accepts_one_explicit_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHAYAK_BRIDGE_HOST", "172.30.0.1")
    assert bridge.bridge_host_from_env() == "172.30.0.1"


@pytest.mark.parametrize("host", ["", "not-an-ip", "0.0.0.0", "::", "224.0.0.1"])
def test_bridge_listener_refuses_invalid_or_wildcard(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SAHAYAK_BRIDGE_HOST", host)
    with pytest.raises(ValueError):
        bridge.bridge_host_from_env()


def _internal_config(skills_dir: Path) -> Any:
    return runner.Config(
        image="hermes-worker:zk4417-acceptance",
        model="sahayak-qwen37-flash",
        network=runner.INTERNAL_NETWORK,
        bridge_url=runner.INTERNAL_BRIDGE_URL,
        research_proxy=runner.INTERNAL_RESEARCH_PROXY,
        skills_dir=skills_dir,
    )


def test_internal_worker_has_only_reviewed_egress_and_skills_mount(tmp_path: Path) -> None:
    argv = runner.start_container_argv(_internal_config(tmp_path), "acc-cloud-t1")
    joined = " ".join(argv)

    assert argv[argv.index("--network") + 1] == "sahayak-hermes-internal"
    assert "--add-host" not in argv
    assert "-p" not in argv and "--publish" not in argv
    assert "type=bind,src=" in joined and ",dst=/opt/data/skills" in joined
    assert joined.count("type=bind") == 1
    assert "HTTP_PROXY=http://172.30.0.3:3128" in argv
    assert "HTTPS_PROXY=http://172.30.0.3:3128" in argv
    assert (
        "NO_PROXY=127.0.0.1,localhost,host.docker.internal,railway.internal,registry.npmjs.org,registry.npmmirror.com,172.30.0.2"
        in argv
    )
    assert "SAHAYAK_BRIDGE_TOKEN" not in joined
    assert "X_SCOPED_TOKEN" not in joined
    assert "TOKEN_HARBOR_API_KEY" not in joined


def test_phase05_default_worker_argv_is_unchanged() -> None:
    argv = runner.start_container_argv(runner.Config(), "acc-legacy-t1")
    assert argv[argv.index("--network") + 1] == "bridge"
    assert argv[argv.index("--add-host") + 1] == "host.docker.internal:host-gateway"
    assert "type=bind" not in " ".join(argv)
    assert "HTTP_PROXY" not in " ".join(argv)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("network", "bridge"),
        ("network", "host"),
        ("bridge_url", "http://host.docker.internal:8791/v1"),
        ("research_proxy", ""),
        ("research_proxy", "http://172.30.0.2:3128"),
    ],
)
def test_internal_worker_refuses_configuration_drift(
    field: str, value: str, tmp_path: Path
) -> None:
    cfg = _internal_config(tmp_path)
    setattr(cfg, field, value)
    with pytest.raises(ValueError):
        runner.start_container_argv(cfg, "acc-invalid-t1")


def test_skills_mount_requires_existing_absolute_real_directory(tmp_path: Path) -> None:
    cfg = _internal_config(tmp_path)
    cfg.skills_dir = None
    with pytest.raises(ValueError, match="persistent learned-skills"):
        runner.start_container_argv(cfg, "acc-invalid-t1")
    cfg.skills_dir = Path("relative/skills")
    with pytest.raises(ValueError, match="existing absolute"):
        runner.start_container_argv(cfg, "acc-invalid-t1")
    cfg.skills_dir = tmp_path / "missing"
    with pytest.raises(ValueError, match="existing absolute"):
        runner.start_container_argv(cfg, "acc-invalid-t1")


def test_skills_probe_uses_uid_10001_and_no_credential() -> None:
    argv = runner.persistent_skills_probe_argv("acc-cloud-t1")
    assert argv[:5] == ["docker", "exec", "--user", "10001:10001", "acc-cloud-t1"]
    assert ".sahayak-write-acc-cloud-t1" in argv[-1]
    assert "SAHAYAK_BRIDGE_TOKEN" not in " ".join(argv)


def test_unwritable_skills_mount_fails_before_auth_or_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _internal_config(tmp_path)
    cfg.ledger_path = tmp_path / "synthetic-ledger.json"
    cfg.ledger_path.write_text(json.dumps({"used_requests": 0}), encoding="utf-8")
    calls: list[list[str]] = []

    def fake_process(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append(argv)
        returncode = 1 if argv[:3] == ["docker", "exec", "--user"] else 0
        return subprocess.CompletedProcess(argv, returncode, "", "")

    monkeypatch.setattr(runner, "wait_for_container_ready", lambda *a, **k: True)
    monkeypatch.setattr(runner, "collect_container_evidence", lambda *a, **k: (None, []))
    monkeypatch.setattr(runner, "scan_collected_files", lambda *a, **k: [])
    monkeypatch.setattr(runner, "validate_task", lambda *a, **k: (False, []))
    monkeypatch.setattr(runner, "remove_container", lambda *a, **k: None)
    task = runner.make_custom_task("create a synthetic file", "task-cloud")

    result = runner.run_live_task(
        cfg,
        task,
        tmp_path / "results",
        "20261215-cloud",
        "synthetic-scoped-token",
        runner=fake_process,
    )

    assert result["status"] == "failed"
    assert len(calls) == 3  # run, skills probe, and best-effort artifact collection
    assert calls[0][:2] == ["docker", "run"]
    assert calls[1][:3] == ["docker", "exec", "--user"]
    assert calls[2][:2] == ["docker", "cp"]
    assert not any("auth" in argv or "chat" in argv for argv in calls)
    manifest = json.loads((tmp_path / "results" / "task-cloud" / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert "uid 10001" in manifest["error"]
    assert manifest["worker_network"] == runner.INTERNAL_NETWORK
    assert "synthetic-scoped-token" not in repr(calls)
