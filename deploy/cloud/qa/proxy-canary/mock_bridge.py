#!/usr/bin/env python3
"""Synthetic local upstream for the disposable proxy canary.

This server is for QA only. It never contacts a provider and never returns the
synthetic bearer credential; callers receive only a boolean match result.
"""

from __future__ import annotations

import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "sahayak-qa-mock-bridge"

    def log_message(self, _format: str, *args: object) -> None:
        return

    def _send(self, status: int, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def _dispatch(self) -> None:
        split = urlsplit(self.path)
        if split.path == "/v1/oversize":
            self._send(200, b"x" * 4096)
            return
        if split.path not in {"/v1/echo", "/v1/models", "/v1/chat/completions"}:
            self._send(404, b'{"error":"mock-not-found"}')
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length < 0 or length > 512 * 1024:
                raise ValueError
            body = self.rfile.read(length) if length else b""
        except (ValueError, OSError):
            self._send(400, b'{"error":"bad-body"}')
            return
        expected = os.environ.get("MOCK_EXPECTED_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        matches = (
            bool(expected)
            and auth.startswith("Bearer ")
            and hmac.compare_digest(auth[len("Bearer ") :], expected)
        )
        response = json.dumps(
            {
                "ok": True,
                "method": self.command,
                "path": split.path,
                "query": split.query,
                "auth_matches_expected": matches,
                "body_length": len(body),
                "test_header": self.headers.get("X-QA-Canary", ""),
                "received_upstream_token": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        self._send(200 if matches else 401, response)

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch
    do_PATCH = _dispatch
    do_OPTIONS = _dispatch
    do_TRACE = _dispatch
    do_HEAD = _dispatch

    def do_CONNECT(self) -> None:
        self._send(405, b'{"error":"mock-connect-refused"}')


def main() -> int:
    host = os.environ.get("MOCK_BIND_HOST", "127.0.0.1")
    port = int(os.environ.get("MOCK_BIND_PORT", "0"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"MOCK_READY {server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
