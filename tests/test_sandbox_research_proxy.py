"""Research-proxy bootstrap contract for the Sandbox worker (2026-12-20).

The bridge-profile Sandbox may route public research traffic through the
Railway-private research proxy. These tests pin the exact allowed endpoint,
the bootstrap allow-list, the worker env/NO_PROXY split (bridge stays direct)
and the Chromium proxy config written into the worker home.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from apps import agent_tasks
from core.hermes_runtime import railway_sandbox as rs

ROOT = Path(__file__).resolve().parents[1]
GOOD = "http://sahayak-research-proxy.railway.internal:3128"


def _load_acceptance() -> ModuleType:
    path = ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py"
    spec = importlib.util.spec_from_file_location("acceptance_runner_proxy_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = _load_acceptance()


def test_sandbox_validator_accepts_only_private_research_proxy() -> None:
    assert rs.validate_research_proxy_url(GOOD) == GOOD
    for bad in (
        "",
        "http://host.docker.internal:3128",
        "https://sahayak-research-proxy.railway.internal:3128",
        "http://user:pass@sahayak-research-proxy.railway.internal:3128",
        "http://sahayak-research-proxy.railway.internal:3128/path",
        "http://sahayak-research-proxy.railway.internal:8080",
        "http://research-proxy.example.com:3128",
    ):
        with pytest.raises(rs.SandboxConfigError):
            rs.validate_research_proxy_url(bad)


def test_bootstrap_env_allows_valid_proxy_and_rejects_other_values() -> None:
    env = {
        "SAHAYAK_BRIDGE_URL": "http://sahaya-prod.railway.internal:8791/v1",
        "SAHAYAK_BRIDGE_MODEL": "sahayak-qwen37-flash",
        "SAHAYAK_BRIDGE_TOKEN": "sahayak-worker-token-0123456789abcdef",
        "SAHAYAK_RESEARCH_PROXY_URL": GOOD,
    }
    cleaned = rs.validate_bootstrap_env(env)
    assert cleaned["SAHAYAK_RESEARCH_PROXY_URL"] == GOOD
    env["SAHAYAK_RESEARCH_PROXY_URL"] = "http://evil.example.com:3128"
    with pytest.raises(rs.SandboxConfigError):
        rs.validate_bootstrap_env(env)


def test_bridge_worker_with_research_proxy_sets_env_and_keeps_bridge_direct() -> None:
    cfg = runner.Config(
        image="hermes-worker:zk4417-browser",
        model="sahayak-qwen37-flash",
        network="bridge",
        bridge_url="http://host.docker.internal:8791/v1",
        research_proxy=GOOD,
    )
    argv = runner.start_container_argv(cfg, "acc-proxy-t1")
    joined = " ".join(argv)
    assert argv[argv.index("--network") + 1] == "bridge"
    assert f"HTTP_PROXY={GOOD}" in argv
    assert f"HTTPS_PROXY={GOOD}" in argv
    assert (
        "NO_PROXY=127.0.0.1,localhost,host.docker.internal,railway.internal,registry.npmjs.org,registry.npmmirror.com"
        in argv
    )
    assert "SAHAYAK_BRIDGE_TOKEN" not in joined


def test_bridge_worker_refuses_untrusted_research_proxy() -> None:
    cfg = runner.Config(
        image="hermes-worker:zk4417-browser",
        model="sahayak-qwen37-flash",
        network="bridge",
        bridge_url="http://host.docker.internal:8791/v1",
        research_proxy="http://172.30.0.3:3128",
    )
    with pytest.raises(ValueError):
        runner.start_container_argv(cfg, "acc-proxy-t2")


def test_worker_config_includes_chromium_proxy_only_when_configured() -> None:
    plain = runner.worker_unattended_config_argv("c1")
    assert "--proxy-server" not in " ".join(plain)
    proxied = runner.worker_unattended_config_argv("c1", GOOD)
    joined = " ".join(proxied)
    assert f"--proxy-server={GOOD}" in joined
    assert "--proxy-bypass-list=" in joined
    assert "host.docker.internal" in joined and ".railway.internal" in joined
    assert "single_query_mode: approve" in joined


def test_agent_task_config_accepts_private_research_proxy_on_bridge() -> None:
    assert agent_tasks._valid_worker_configuration(
        "bridge", "http://x.railway.internal:8791/v1", GOOD, None
    )
    assert agent_tasks._valid_worker_configuration(
        "bridge", "http://x.railway.internal:8791/v1", "", None
    )
    assert not agent_tasks._valid_worker_configuration(
        "bridge",
        "http://x.railway.internal:8791/v1",
        "http://sahayak-research-proxy.railway.internal:9999",
        None,
    )
    assert not agent_tasks._valid_worker_configuration(
        "bridge", "http://x.railway.internal:8791/v1", "http://public.example.com:3128", None
    )
