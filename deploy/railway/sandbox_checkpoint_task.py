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


class _Forwarder:
    """TCP forwarding from the Docker host gateway to the private bridge proxy."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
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
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((self.host, self.port), timeout=15)
            client.settimeout(300)
            upstream.settimeout(300)

            def pump(source: socket.socket, destination: socket.socket) -> None:
                try:
                    while not self._stop.is_set():
                        chunk = source.recv(65536)
                        if not chunk:
                            break
                        destination.sendall(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        destination.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            request_thread = threading.Thread(target=pump, args=(client, upstream), daemon=True)
            response_thread = threading.Thread(target=pump, args=(upstream, client), daemon=True)
            request_thread.start()
            response_thread.start()
            request_thread.join()
            response_thread.join()
        except OSError:
            pass
        finally:
            if upstream is not None:
                upstream.close()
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
        forwarder = _Forwarder(split.hostname, target_port)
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
