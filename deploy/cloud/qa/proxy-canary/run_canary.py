#!/usr/bin/env python3
"""Disposable, credential-free dynamic canary for the Sahayak Phase 6 proxies.

Runs the real bridge_proxy.py and research_proxy.py as child processes with
synthetic tokens and a mock upstream. It does not use real provider credentials,
Docker, the production tree, or any authorization ledger. In local mode the
proxies bind loopback; container network isolation remains a Linux/VPS check.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
BRIDGE_PROXY = ROOT / "deploy/cloud/hermes/bridge-proxy/bridge_proxy.py"
RESEARCH_PROXY = ROOT / "deploy/cloud/hermes/research-proxy/research_proxy.py"
MOCK_BRIDGE = Path(__file__).resolve().parent / "mock_bridge.py"

WORKER_TOKEN = "QA_ONLY_SYNTHETIC_WORKER_TOKEN_DO_NOT_USE"
UPSTREAM_TOKEN = "QA_ONLY_SYNTHETIC_UPSTREAM_TOKEN_DO_NOT_USE"
QUERY = "synthetic-query"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_tcp(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"child did not listen on loopback port {port}")


def _raw_http(
    port: int,
    request: bytes,
    *,
    timeout: float = 15.0,
    headers_only: bool = False,
) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(request)
        if headers_only:
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            status = _status(data)
            return status, data
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > 2 * 1024 * 1024:
                break
    return _status(data), data


def _status(response: bytes) -> int:
    first = response.split(b"\r\n", 1)[0]
    parts = first.split()
    if len(parts) < 2 or not parts[1].isdigit():
        raise RuntimeError(f"invalid HTTP status line: {first[:80]!r}")
    return int(parts[1])


def _body(response: bytes) -> bytes:
    return response.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in response else b""


def _bridge_request(
    method: str,
    target: str,
    *,
    token: str | None = WORKER_TOKEN,
    body: bytes = b"",
    extra: tuple[tuple[str, str], ...] = (),
) -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: localhost", "Connection: close"]
    if token is not None:
        lines.append(f"Authorization: Bearer {token}")
    if body:
        lines.append(f"Content-Length: {len(body)}")
    lines.extend(f"{key}: {value}" for key, value in extra)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str) -> None:
    checks.append({"name": name, "status": "PASS" if ok else "FAIL", "detail": detail})


def _start_child(
    script: Path,
    *,
    env_updates: dict[str, str],
    log_dir: Path,
    name: str,
) -> tuple[subprocess.Popen[bytes], Any, Any]:
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": os.environ.get("PATH", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(env_updates)
    stdout = open(log_dir / f"{name}.out.log", "wb")
    stderr = open(log_dir / f"{name}.err.log", "wb")
    child = subprocess.Popen(
        [sys.executable, str(script)],
        env=env,
        stdout=stdout,
        stderr=stderr,
        cwd=str(script.parent),
    )
    return child, stdout, stderr


def _stop_child(child: subprocess.Popen[bytes] | None, handles: list[Any]) -> None:
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
    for handle in handles:
        try:
            handle.close()
        except OSError:
            pass


def _run_bridge_canary(log_dir: Path, checks: list[dict[str, Any]]) -> None:
    mock_port = _free_port()
    proxy_port = _free_port()
    mock_child = None
    mock_handles: list[Any] = []
    proxy_child = None
    proxy_handles: list[Any] = []
    try:
        mock_child, out, err = _start_child(
            MOCK_BRIDGE,
            env_updates={
                "MOCK_BIND_HOST": "127.0.0.1",
                "MOCK_BIND_PORT": str(mock_port),
                "MOCK_EXPECTED_TOKEN": UPSTREAM_TOKEN,
            },
            log_dir=log_dir,
            name="mock_bridge",
        )
        mock_handles = [out, err]
        _wait_tcp(mock_port)
        proxy_child, out, err = _start_child(
            BRIDGE_PROXY,
            env_updates={
                "PROXY_LISTEN_HOST": "127.0.0.1",
                "PROXY_LISTEN_PORT": str(proxy_port),
                "UPSTREAM_HOST": "127.0.0.1",
                "UPSTREAM_PORT": str(mock_port),
                "WORKER_TOKEN": WORKER_TOKEN,
                "UPSTREAM_TOKEN": UPSTREAM_TOKEN,
                "MAX_BODY": "64",
                "MAX_RESPONSE": "1024",
                "UPSTREAM_TIMEOUT": "5",
            },
            log_dir=log_dir,
            name="bridge_proxy",
        )
        proxy_handles = [out, err]
        _wait_tcp(proxy_port)

        status, response = _raw_http(
            proxy_port,
            _bridge_request(
                "GET",
                f"/v1/echo?q={QUERY}",
                extra=(("X-QA-Canary", "forwarded"),),
            ),
        )
        payload = json.loads(_body(response).decode("utf-8")) if status == 200 else {}
        ok = (
            status == 200
            and payload.get("auth_matches_expected") is True
            and payload.get("query") == f"q={QUERY}"
            and payload.get("test_header") == "forwarded"
            and payload.get("received_upstream_token") is False
        )
        _check(checks, "bridge_valid_get_and_upstream_token_restamp", ok, f"status={status}")

        status, response = _raw_http(
            proxy_port, _bridge_request("POST", "/v1/echo", body=b'{"ok":1}')
        )
        payload = (
            json.loads(_body(response).decode("utf-8"))
            if status == 200 and _body(response).strip()
            else {}
        )
        _check(
            checks,
            "bridge_valid_post_body_forwarded",
            status == 200 and payload.get("method") == "POST" and payload.get("body_length") == 8,
            f"status={status} body_length={payload.get('body_length')}",
        )

        status, _ = _raw_http(
            proxy_port, _bridge_request("GET", "/v1/models", token="wrong-synthetic-token")
        )
        _check(checks, "bridge_wrong_token_rejected", status == 401, f"status={status}")

        status, _ = _raw_http(
            proxy_port, _bridge_request("GET", "/v1/models", token=UPSTREAM_TOKEN)
        )
        _check(
            checks, "bridge_upstream_token_not_accepted_inbound", status == 401, f"status={status}"
        )

        status, _ = _raw_http(proxy_port, _bridge_request("GET", "/v1/models", token=None))
        _check(checks, "bridge_missing_token_rejected", status == 401, f"status={status}")

        for label, target, expected in (
            ("path_outside_allowlist", "/v2/models", 404),
            ("single_decoded_traversal", "/v1/%2e%2e/private", 404),
            ("double_decoded_traversal", "/v1/%252e%252e/private", 404),
            ("double_slash_rejected", "/v1//private", 404),
            ("absolute_form_target", "http://evil.invalid/v1/x", 400),
        ):
            status, _ = _raw_http(proxy_port, _bridge_request("GET", target))
            _check(
                checks,
                f"bridge_{label}",
                status == expected,
                f"status={status} expected={expected}",
            )

        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "HEAD", "CONNECT"):
            response = _raw_http(proxy_port, _bridge_request(method, "/v1/models"))
            status = response[0]
            _check(
                checks,
                f"bridge_method_{method.lower()}_rejected",
                status == 405,
                f"status={status}",
            )

        status, _ = _raw_http(
            proxy_port,
            _bridge_request("POST", "/v1/echo", body=b"x" * 65),
        )
        _check(checks, "bridge_request_body_limit", status == 413, f"status={status}")

        status, _ = _raw_http(proxy_port, _bridge_request("GET", "/v1/oversize"))
        _check(checks, "bridge_response_limit", status == 502, f"status={status}")

        status, _ = _raw_http(
            proxy_port, _bridge_request("GET", "/v1/echo", token="wrong-synthetic-token")
        )
        _check(checks, "bridge_bad_token_response_local_denial", status == 401, f"status={status}")
    finally:
        _stop_child(proxy_child, proxy_handles)
        _stop_child(mock_child, mock_handles)


def _research_request(target: str, method: str = "GET", body: bytes = b"") -> bytes:
    lines = [
        f"{method} {target} HTTP/1.1",
        "Host: example.com",
        "Connection: close",
    ]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body


def _run_research_canary(log_dir: Path, checks: list[dict[str, Any]], *, public: bool) -> None:
    proxy_port = _free_port()
    child = None
    handles: list[Any] = []
    try:
        child, out, err = _start_child(
            RESEARCH_PROXY,
            env_updates={
                "PROXY_LISTEN_HOST": "127.0.0.1",
                "PROXY_LISTEN_PORT": str(proxy_port),
                "MAX_BODY": "64",
                "MAX_RESPONSE": "65536",
                "MAX_TUNNEL_BYTES": "4096",
                "MAX_TUNNEL_SECONDS": "15",
                "IDLE_TIMEOUT": "10",
                "UPSTREAM_TIMEOUT": "5",
            },
            log_dir=log_dir,
            name="research_proxy",
        )
        handles = [out, err]
        _wait_tcp(proxy_port)

        for label, request, expected in (
            ("http_loopback_refused", _research_request("http://127.0.0.1/"), 403),
            ("http_ipv6_loopback_refused", _research_request("http://[::1]/"), 403),
            (
                "http_metadata_refused",
                _research_request("http://169.254.169.254/latest/meta-data/"),
                403,
            ),
            ("http_multicast_refused", _research_request("http://224.0.0.1/"), 403),
            ("http_relative_target_refused", _research_request("/relative"), 403),
            ("http_userinfo_refused", _research_request("http://user:pass@example.com/"), 403),
            ("http_nonstandard_port_refused", _research_request("http://example.com:8080/"), 403),
            ("connect_loopback_refused", _research_request("127.0.0.1:443", "CONNECT"), 403),
            ("connect_metadata_refused", _research_request("169.254.169.254:443", "CONNECT"), 403),
            ("connect_wrong_port_refused", _research_request("example.com:80", "CONNECT"), 403),
            (
                "http_body_limit_before_connect",
                _research_request("http://1.1.1.1/", body=b"x" * 65),
                413,
            ),
        ):
            status, _ = _raw_http(proxy_port, request, headers_only=True)
            _check(
                checks,
                f"research_{label}",
                status == expected,
                f"status={status} expected={expected}",
            )

        if not public:
            return

        # Public network checks target only example.com and a public DNS address.
        status, response = _raw_http(
            proxy_port,
            _research_request("http://example.com/"),
        )
        _check(
            checks,
            "research_public_example_http",
            status in {200, 301, 302, 307, 308},
            f"status={status}",
        )

        status, response = _raw_http(
            proxy_port,
            _research_request("example.com:443", "CONNECT"),
            headers_only=True,
        )
        _check(
            checks,
            "research_public_example_connect_443",
            status == 200,
            f"status={status} response={response.split(b' ')[0:2]!r}",
        )

        # A tiny response cap proves the actual public response is fetched and
        # rejected without exposing any body content in the report. Use a
        # separate proxy instance because the valid request above needs room.
        _stop_child(child, handles)
        child = None
        handles = []
        cap_port = _free_port()
        child, out, err = _start_child(
            RESEARCH_PROXY,
            env_updates={
                "PROXY_LISTEN_HOST": "127.0.0.1",
                "PROXY_LISTEN_PORT": str(cap_port),
                "MAX_BODY": "64",
                "MAX_RESPONSE": "16",
                "MAX_TUNNEL_BYTES": "4096",
                "MAX_TUNNEL_SECONDS": "15",
                "IDLE_TIMEOUT": "10",
                "UPSTREAM_TIMEOUT": "5",
            },
            log_dir=log_dir,
            name="research_proxy_cap",
        )
        handles = [out, err]
        _wait_tcp(cap_port)
        status, _ = _raw_http(cap_port, _research_request("http://example.com/"))
        _check(checks, "research_public_response_cap", status == 502, f"status={status}")
    finally:
        _stop_child(child, handles)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skip-public", action="store_true")
    args = parser.parse_args()
    checks: list[dict[str, Any]] = []
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="sahayak-proxy-canary-") as tmp:
        log_dir = Path(tmp)
        try:
            _run_bridge_canary(log_dir, checks)
        except Exception as exc:
            _check(checks, "bridge_canary_runtime", False, type(exc).__name__)
        try:
            _run_research_canary(log_dir, checks, public=not args.skip_public)
        except Exception as exc:
            _check(checks, "research_canary_runtime", False, type(exc).__name__)
        # Logs are inspected only to determine non-empty diagnostics, and are
        # never copied into the report because they may contain request data.
        log_files = sorted(path.name for path in log_dir.iterdir())
    passed = sum(check["status"] == "PASS" for check in checks)
    failed = sum(check["status"] == "FAIL" for check in checks)
    report = {
        "schema": "sahayak.phase06.proxy_canary.v1",
        "mode": "local-processes",
        "synthetic_credentials_only": True,
        "docker_network_isolation_tested": False,
        "host_gateway_172_30_0_1_tested": False,
        "duration_seconds": round(time.time() - started, 2),
        "passed": passed,
        "failed": failed,
        "status": "PASS" if failed == 0 else "FAIL",
        "checks": checks,
        "log_files_created": log_files,
    }
    encoded = json.dumps(report, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
