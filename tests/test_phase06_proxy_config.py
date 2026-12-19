"""Offline security and topology checks for Phase 6 proxy assets."""

from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


research: Any = _load(
    "sahayak_phase06_research_proxy",
    ROOT / "deploy" / "cloud" / "hermes" / "research-proxy" / "research_proxy.py",
)
bridge_proxy: Any = _load(
    "sahayak_phase06_bridge_proxy",
    ROOT / "deploy" / "cloud" / "hermes" / "bridge-proxy" / "bridge_proxy.py",
)


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "10.0.0.8", "169.254.169.254", "::1", "224.0.0.1", "ff02::1"],
)
def test_research_proxy_refuses_nonpublic_literals(host: str) -> None:
    with pytest.raises(ValueError, match="non-public"):
        research.public_addresses(host, 443)


def test_research_proxy_refuses_mixed_public_and_private_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        research.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(ValueError, match="non-public"):
        research.public_addresses("synthetic.invalid", 443)


def test_research_proxy_accepts_public_ip_without_connecting() -> None:
    addresses = research.public_addresses("8.8.8.8", 443)
    assert addresses == [(socket.AF_INET, ("8.8.8.8", 443))]


@pytest.mark.parametrize("host", ["", "localhost", "0.0.0.0", "::", "224.0.0.1"])
def test_bridge_proxy_requires_one_explicit_unicast_listener(host: str) -> None:
    with pytest.raises(ValueError):
        bridge_proxy.validated_listen_host(host)
    assert bridge_proxy.validated_listen_host("172.30.0.2") == "172.30.0.2"


def test_bridge_proxy_separates_worker_and_upstream_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bridge_proxy, "WORKER_TOKEN", "synthetic-worker")
    monkeypatch.setattr(bridge_proxy, "UPSTREAM_TOKEN", "synthetic-upstream")
    handler = object.__new__(bridge_proxy.Handler)
    handler.headers = {"Authorization": "Bearer synthetic-worker"}
    assert handler._check_auth() is True
    handler.headers = {"Authorization": "Bearer synthetic-upstream"}
    assert handler._check_auth() is False


def test_bridge_proxy_rejects_nested_traversal_and_routes_all_methods() -> None:
    decoded = bridge_proxy._fully_decode("/v1/%252e%252e/private")
    assert bridge_proxy._path_is_traversal(decoded) is True
    for method in ("do_PUT", "do_DELETE", "do_PATCH", "do_OPTIONS", "do_TRACE"):
        assert getattr(bridge_proxy.Handler, method) is bridge_proxy.Handler._dispatch


class _RelaySocket:
    def __init__(self, incoming: list[bytes] | None = None) -> None:
        self.incoming = list(incoming or [])
        self.send_results: list[object] = [BlockingIOError(), 2, 4]
        self.sent = bytearray()

    def setblocking(self, _flag: bool) -> None:
        return

    def recv(self, _size: int) -> bytes:
        return self.incoming.pop(0)

    def send(self, buffer: bytearray) -> int:
        result = self.send_results.pop(0)
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, int)
        self.sent.extend(buffer[:result])
        return result


def test_research_relay_tolerates_backpressure_and_partial_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RelaySocket([b"abcdef", b""])
    upstream = _RelaySocket()
    selections = iter(
        [
            ((client,), (), ()),
            ((), (upstream,), ()),
            ((), (upstream,), ()),
            ((), (upstream,), ()),
            ((client,), (), ()),
        ]
    )
    monkeypatch.setattr(
        research.select,
        "select",
        lambda *_args: next(selections),
    )
    handler = object.__new__(research.Handler)
    handler.connection = client
    handler._relay(upstream)
    assert upstream.sent == b"abcdef"
    assert upstream.send_results == []


@pytest.mark.parametrize(
    "target",
    ["example.com:80", "user@example.com:443", "example.com:443/path", ""],
)
def test_connect_authority_is_narrow(target: str) -> None:
    with pytest.raises(ValueError):
        research._split_authority(target, 443)
    assert research._split_authority("example.com:443", 443) == ("example.com", 443)


@pytest.mark.parametrize(
    "target",
    [
        "/relative",
        "https://example.com/",
        "http://user:pass@example.com/",
        "http://example.com:8080/",
    ],
)
def test_http_forwarding_requires_plain_public_absolute_web_url(target: str) -> None:
    with pytest.raises(ValueError):
        research._http_target(target)
    split, host, port, path = research._http_target("http://example.com/search?q=one")
    assert (host, port, path) == ("example.com", 80, "/search?q=one")
    assert split.netloc == "example.com"


def test_compose_worker_network_and_proxy_topology() -> None:
    compose_path = ROOT / "deploy" / "cloud" / "hermes" / "compose.yaml"
    document = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = document["services"]
    networks = document["networks"]

    assert networks["hermes-internal"]["name"] == "sahayak-hermes-internal"
    assert networks["hermes-internal"]["internal"] is True
    assert networks["hermes-egress"]["internal"] is False
    for service in services.values():
        assert "ports" not in service
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert "volumes" not in service
    assert list(services["bridge-proxy"]["networks"]) == ["hermes-internal"]
    assert set(services["research-proxy"]["networks"]) == {"hermes-internal", "hermes-egress"}
    assert services["bridge-proxy"]["environment"]["UPSTREAM_HOST"] == "172.30.0.1"
    assert services["research-proxy"]["environment"]["PROXY_LISTEN_HOST"] == "172.30.0.3"


def test_cloud_env_examples_contain_only_placeholder_credentials() -> None:
    runtime = ROOT / "deploy" / "cloud" / "runtime"
    app = (runtime / "sahayak.env.example").read_text(encoding="utf-8")
    bridge = (runtime / "bridge.env.example").read_text(encoding="utf-8")
    proxy = (runtime / "hermes-proxy.env.example").read_text(encoding="utf-8")

    assert "LLM_MODEL_FAST=ollama_chat/gemma3:4b" in app
    assert "LLM_MODEL_SMART=ollama_chat/gemma3:4b" in app
    assert "LLM_ALLOW_CLOUD=false" in app
    assert "OLLAMA_BASE_URL=http://localhost:11434" in app
    assert "SAHAYAK_TASK_NETWORK=sahayak-hermes-internal" in app
    assert "SAHAYAK_R2_ENABLED=false" in app
    assert "SAHAYAK_BRIDGE_HOST=172.30.0.1" in bridge
    for content in (app, bridge, proxy):
        for line in content.splitlines():
            if any(name in line for name in ("TOKEN=", "KEY=", "PASSWORD=")):
                assert "replace-with" in line or line.rstrip().endswith("=")


def test_local_proxy_canary_offline(tmp_path: Path) -> None:
    report_path = tmp_path / "proxy-canary.json"
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "deploy/cloud/qa/proxy-canary/run_canary.py"),
            "--skip-public",
            "--output",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    assert report["synthetic_credentials_only"] is True
    assert report["docker_network_isolation_tested"] is False
    assert report["failed"] == 0
