#!/usr/bin/env python3
"""Task wrapper executed inside the Railway checkpoint Sandbox.

It runs the existing Phase 5 acceptance harness against the preloaded isolated
Hermes worker image, bridges worker HTTP traffic on the default Docker gateway
to the Railway private bridge proxy, and exports staged artifacts + learned
skills over a bounded base64 archive on stdout. Credentials stay in Sandbox
environment variables; no provider key enters this Sandbox.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

WORKSPACE = Path("/workspace")
RESULTS_DIR = WORKSPACE / "results"
SKILLS_DIR = WORKSPACE / "skills"
SEED_DIR = WORKSPACE / "seed"
RUNNER = Path("/opt/sahayak/run_acceptance.py")
WORKER_IMAGE = "hermes-worker:zk4417-browser"
BRIDGE_LISTEN_PORT = 8791

_RESULT_MARKER = "SAHAYAK_SANDBOX_RESULT_JSON="
_ARCHIVE_BEGIN = "SAHAYAK_SANDBOX_ARCHIVE_BEGIN"
_ARCHIVE_END = "SAHAYAK_SANDBOX_ARCHIVE_END"


def _env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if required and not value:
        raise ValueError(f"missing required Sandbox variable {name}")
    return value


def _safe_extract_tar(blob: bytes, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
        total = 0
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError("archive contains a non-regular entry")
            name = member.name.lstrip("./")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise ValueError("archive contains an unsafe path")
            destination = (root / name).resolve()
            if destination != root and root not in destination.parents:
                raise ValueError("archive escapes target directory")
            total += int(member.size)
            if total > 64 * 1024 * 1024:
                raise ValueError("archive exceeds size bound")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError("archive entry could not be read")
            with destination.open("wb") as handle:
                shutil.copyfileobj(extracted, handle)


def _prepare_worker_owned_dir(path: Path) -> None:
    """Make a host dir writable by the UID 10001 worker container bind mount."""
    path.mkdir(parents=True, exist_ok=True)
    for current, dirs, files in os.walk(path):
        os.chown(current, 10001, 10001)
        os.chmod(current, 0o755)
        for name in (*dirs, *files):
            target = Path(current) / name
            if target.is_symlink():
                continue
            os.chown(target, 10001, 10001)
            os.chmod(target, 0o755 if target.is_dir() else 0o644)


def _build_skills_archive() -> str:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(SKILLS_DIR.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(SKILLS_DIR)
            archive.add(path, arcname=rel.as_posix(), recursive=False)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _inject_provider_snapshot(
    request: bytes, *, selection_id: str, version: int, config_hash: str
) -> bytes:
    """Add a validated immutable task provider fingerprint to bridge chat JSON."""
    header_end = request.find(b"\r\n\r\n")
    if header_end < 0:
        raise ValueError("malformed worker HTTP request")
    header = request[:header_end]
    body = request[header_end + 4 :]
    first_line = header.split(b"\r\n", 1)[0]
    if b" /v1/chat/completions " not in first_line:
        return request
    try:
        content_length_line = next(
            line
            for line in header.split(b"\r\n")[1:]
            if line.lower().startswith(b"content-length:")
        )
        content_length = int(content_length_line.partition(b":")[2].strip())
    except (StopIteration, ValueError):
        raise ValueError("chat request must have a valid Content-Length") from None
    if content_length != len(body) or content_length > 256 * 1024:
        raise ValueError("chat request body length is invalid")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("chat request body must be JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("chat request body must be a JSON object")
    if payload.get("selection_id") not in (None, selection_id):
        raise ValueError("chat request attempted to override provider selection")
    if payload.get("selection_version") not in (None, version):
        raise ValueError("chat request attempted to override provider version")
    if payload.get("selection_config_hash") not in (None, config_hash):
        raise ValueError("chat request attempted to override provider fingerprint")
    payload["selection_id"] = selection_id
    payload["selection_version"] = version
    payload["selection_config_hash"] = config_hash
    updated_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    lines = [
        line
        for line in header.split(b"\r\n")
        if not line.lower().startswith((b"content-length:", b"connection:"))
    ]
    lines.append(f"Content-Length: {len(updated_body)}".encode("ascii"))
    lines.append(b"Connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n" + updated_body


class _Forwarder:
    """Bounded bridge forwarder with an optional task-pinned provider snapshot."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        selection_id: str | None = None,
        selection_version: int | None = None,
        selection_config_hash: str | None = None,
    ) -> None:
        snapshot_values = (selection_id, selection_version, selection_config_hash)
        if any(value is not None for value in snapshot_values) and not all(
            value is not None for value in snapshot_values
        ):
            raise ValueError("task provider snapshot must be complete")
        if selection_id is not None and (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", selection_id)
            or not isinstance(selection_version, int)
            or isinstance(selection_version, bool)
            or selection_version < 1
            or not isinstance(selection_config_hash, str)
            or not re.fullmatch(r"[0-9a-f]{64}", selection_config_hash)
        ):
            raise ValueError("task provider snapshot is invalid")
        self.host = host
        self.port = port
        self.selection_id = selection_id
        self.selection_version = selection_version
        self.selection_config_hash = selection_config_hash
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("0.0.0.0", BRIDGE_LISTEN_PORT))
        server.listen(16)
        server.settimeout(0.5)
        self._server = server
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        assert self._server is not None
        while not self._stop.is_set():
            try:
                client, _addr = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._relay_client, args=(client,), daemon=True).start()

    def _relay_client(self, client: socket.socket) -> None:
        import http.client

        try:
            client.settimeout(300)
            reader = client.makefile("rb")
            while not self._stop.is_set():
                request_line = reader.readline(16_385)
                if not request_line:
                    break
                if len(request_line) > 16_384 or not request_line.endswith(b"\r\n"):
                    break
                header_lines: list[bytes] = []
                total_header_bytes = len(request_line)
                while True:
                    line = reader.readline(16_385)
                    if not line or len(line) > 16_384:
                        raise ValueError("worker HTTP headers exceed limit")
                    total_header_bytes += len(line)
                    if total_header_bytes > 16_384:
                        raise ValueError("worker HTTP headers exceed limit")
                    if line == b"\r\n":
                        break
                    header_lines.append(line.rstrip(b"\r\n"))
                lengths = [
                    line.partition(b":")[2].strip()
                    for line in header_lines
                    if line.lower().startswith(b"content-length:")
                ]
                if len(lengths) > 1 or any(
                    line.lower().startswith(b"transfer-encoding:") for line in header_lines
                ):
                    raise ValueError("worker HTTP framing is ambiguous")
                body_length = int(lengths[0]) if lengths else 0
                if body_length < 0 or body_length > 256 * 1024:
                    raise ValueError("worker HTTP body exceeds limit")
                body = reader.read(body_length) if body_length else b""
                if len(body) != body_length:
                    break
                request = request_line + b"\r\n".join(header_lines) + b"\r\n\r\n" + body
                if self.selection_id is not None:
                    request = _inject_provider_snapshot(
                        request,
                        selection_id=self.selection_id,
                        version=int(self.selection_version or 0),
                        config_hash=str(self.selection_config_hash or ""),
                    )
                rewritten_header, _, rewritten_body = request.partition(b"\r\n\r\n")
                method, target, _version = (
                    rewritten_header.split(b"\r\n", 1)[0].decode("ascii").split()
                )
                outbound_headers: dict[str, str] = {}
                for line in rewritten_header.split(b"\r\n")[1:]:
                    name, separator, value = line.decode("latin-1").partition(":")
                    if separator and name.lower() not in {"host", "connection", "content-length"}:
                        outbound_headers[name] = value.strip()
                outbound_headers["Content-Length"] = str(len(rewritten_body))
                outbound_headers["Connection"] = "close"
                connection = http.client.HTTPConnection(self.host, self.port, timeout=300)
                try:
                    connection.request(
                        method, target, body=rewritten_body or None, headers=outbound_headers
                    )
                    response = connection.getresponse()
                    response_body = response.read(4 * 1024 * 1024 + 1)
                    if len(response_body) > 4 * 1024 * 1024:
                        raise ValueError("bridge response exceeds limit")
                    status = f"HTTP/1.1 {response.status} {response.reason}\r\n".encode("latin-1")
                    response_headers = [
                        (name, value)
                        for name, value in response.getheaders()
                        if name.lower() not in {"connection", "content-length", "transfer-encoding"}
                    ]
                finally:
                    connection.close()
                client.sendall(status)
                for name, value in response_headers:
                    client.sendall(f"{name}: {value}\r\n".encode("latin-1"))
                client.sendall(
                    f"Content-Length: {len(response_body)}\r\nConnection: keep-alive\r\n\r\n".encode(
                        "ascii"
                    )
                )
                client.sendall(response_body)
        except (OSError, ValueError, UnicodeError):
            pass
        finally:
            client.close()

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.close()


def main() -> int:
    try:
        bridge_url = _env("SAHAYAK_BRIDGE_URL")
        model = _env("SAHAYAK_BRIDGE_MODEL")
        token = _env("SAHAYAK_BRIDGE_TOKEN")
        run_id = _env("SAHAYAK_TASK_RUN_ID")
        prompt_b64 = _env("SAHAYAK_TASK_PROMPT_B64")
        timeout_seconds = int(_env("SAHAYAK_TASK_TIMEOUT", required=False) or "600")
        dry_run = _env("SAHAYAK_TASK_DRY_RUN", required=False).lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        split = urlsplit(bridge_url)
        if split.scheme != "http" or not split.hostname:
            raise ValueError("Sandbox bridge URL must be private HTTP /v1")
        target_port = split.port or 80
        research_proxy = _env("SAHAYAK_RESEARCH_PROXY_URL", required=False)
        if research_proxy:
            proxy_split = urlsplit(research_proxy)
            proxy_host = (proxy_split.hostname or "").lower().rstrip(".")
            if (
                proxy_split.scheme != "http"
                or proxy_split.username
                or proxy_split.password
                or proxy_split.query
                or proxy_split.fragment
                or proxy_split.path not in ("", "/")
                or not proxy_host.endswith(".railway.internal")
                or proxy_split.port != 3128
            ):
                raise ValueError("Sandbox research proxy URL must be a private http endpoint")
        prompt = base64.b64decode(prompt_b64, validate=True).decode("utf-8")
        if not prompt.strip() or len(prompt) > 128 * 1024:
            raise ValueError("task prompt is empty or too large")
        if not run_id or "/" in run_id or "\\" in run_id or run_id in {".", ".."}:
            raise ValueError("invalid Sandbox task run id")
        if not 1 <= timeout_seconds <= 3600:
            raise ValueError("invalid Sandbox task timeout")
        selection_id = _env("SAHAYAK_TASK_SELECTION_ID", required=False)
        raw_provider_version = _env("SAHAYAK_TASK_PROVIDER_VERSION", required=False)
        provider_config_hash = _env("SAHAYAK_TASK_PROVIDER_CONFIG_HASH", required=False)
        snapshot_values = (selection_id, raw_provider_version, provider_config_hash)
        if any(snapshot_values) and not all(snapshot_values):
            raise ValueError("provider snapshot bootstrap values are incomplete")
        provider_version: int | None = None
        if all(snapshot_values):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", selection_id):
                raise ValueError("provider selection ID is invalid")
            provider_version = int(raw_provider_version)
            if provider_version < 1 or not re.fullmatch(r"[0-9a-f]{64}", provider_config_hash):
                raise ValueError("provider snapshot fingerprint is invalid")
        skills_b64 = _env("SAHAYAK_TASK_SKILLS_B64", required=False)
        if skills_b64:
            try:
                _safe_extract_tar(base64.b64decode(skills_b64, validate=True), SKILLS_DIR)
            except Exception as exc:
                raise ValueError("Sandbox skills archive is invalid") from exc
        else:
            SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        _prepare_worker_owned_dir(SKILLS_DIR)
        seed_b64 = _env("SAHAYAK_TASK_SEED_B64", required=False)
        if seed_b64:
            try:
                _safe_extract_tar(base64.b64decode(seed_b64, validate=True), SEED_DIR)
            except Exception as exc:
                raise ValueError("Sandbox checkpoint seed archive is invalid") from exc
            _prepare_worker_owned_dir(SEED_DIR)
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        _prepare_worker_owned_dir(RESULTS_DIR)
        run_dir = Path(tempfile.mkdtemp(prefix="sahayak-run-", dir="/run"))
        prompt_file = run_dir / "prompt.txt"
        token_file = run_dir / "token.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        token_file.write_text(token, encoding="utf-8")
        os.chmod(prompt_file, 0o600)
        os.chmod(token_file, 0o600)
        forwarder = _Forwarder(
            split.hostname,
            target_port,
            selection_id=selection_id or None,
            selection_version=provider_version,
            selection_config_hash=provider_config_hash or None,
        )
        forwarder.start()
        cmd = [
            "python3",
            str(RUNNER),
            "--image",
            WORKER_IMAGE,
            "--custom-prompt",
            prompt,
            "--task-slug",
            run_id,
            "--results-dir",
            str(RESULTS_DIR),
            "--token-file",
            str(token_file),
            "--model",
            model,
            "--timeout",
            str(timeout_seconds),
            "--skills-dir",
            str(SKILLS_DIR),
            "--network",
            "bridge",
            "--bridge-url",
            f"http://host.docker.internal:{BRIDGE_LISTEN_PORT}/v1",
        ]
        if seed_b64:
            cmd.extend(("--seed-dir", str(SEED_DIR)))
        if research_proxy:
            cmd.extend(("--research-proxy", research_proxy))
        if dry_run:
            cmd.append("--dry-run")
        log_path = WORKSPACE / "runner.log"
        with log_path.open("w", encoding="utf-8") as log_handle:
            try:
                completed = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    timeout=timeout_seconds + 60,
                    check=False,
                )
                rc = int(completed.returncode)
            except subprocess.TimeoutExpired:
                rc = 124
        forwarder.stop()
        shutil.rmtree(run_dir, ignore_errors=True)

        archive_buffer = io.BytesIO()
        with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
            for name, base in (("results", RESULTS_DIR), ("skills", SKILLS_DIR)):
                if not base.is_dir():
                    continue
                for path in sorted(base.rglob("*")):
                    if path.is_symlink() or not path.is_file():
                        continue
                    rel = path.relative_to(base)
                    data = path.read_bytes()
                    info = tarfile.TarInfo(f"{name}/{rel.as_posix()}")
                    info.size = len(data)
                    info.mtime = 0
                    archive.addfile(info, io.BytesIO(data))
        encoded = base64.b64encode(archive_buffer.getvalue()).decode("ascii")
        if len(encoded) > 48 * 1024 * 1024:
            print(
                _RESULT_MARKER + json.dumps({"rc": 1, "archive_error": "too_large"}),
                flush=True,
            )
            return 1
        print(_RESULT_MARKER + json.dumps({"rc": rc}), flush=True)
        print(_ARCHIVE_BEGIN, flush=True)
        print(encoded, flush=True)
        print(_ARCHIVE_END, flush=True)
        return rc
    except Exception as exc:
        print(
            _RESULT_MARKER + json.dumps({"rc": 2, "error_type": type(exc).__name__}),
            flush=True,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
