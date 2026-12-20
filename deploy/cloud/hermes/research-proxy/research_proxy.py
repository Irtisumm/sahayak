#!/usr/bin/env python3
"""Bounded public-web egress for isolated Hermes workers.

The worker reaches this listener only through the internal Compose network. This
proxy alone has a second outbound interface. It accepts absolute-form HTTP on
port 80 and CONNECT to HTTPS port 443, resolves destinations itself, and refuses
non-public addresses. It never forwards credentials or logs request URLs.
"""

from __future__ import annotations

import ipaddress
import os
import select
import socket
import sys
import threading
import time
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import SplitResult, urlsplit, urlunsplit


def _detect_private_listen_host() -> str:
    """Resolve this container's Railway private-network IP for binding.

    The proxy must bind ONE explicit private interface (never 0.0.0.0), but
    on Railway the private IP is dynamic. The service's own private DNS name
    (RAILWAY_PRIVATE_DOMAIN, injected with private networking) resolves to it.
    """
    domain = os.environ.get("RAILWAY_PRIVATE_DOMAIN", "").strip()
    if not domain:
        return ""
    try:
        import socket

        return socket.gethostbyname(domain)
    except OSError:
        return ""


LISTEN_HOST = os.environ.get("PROXY_LISTEN_HOST", "").strip() or _detect_private_listen_host()
LISTEN_PORT = int(os.environ.get("PROXY_LISTEN_PORT", "3128"))
MAX_BODY = int(os.environ.get("MAX_BODY", str(2 * 1024 * 1024)))
MAX_RESPONSE = int(os.environ.get("MAX_RESPONSE", str(16 * 1024 * 1024)))
MAX_TUNNEL_BYTES = int(os.environ.get("MAX_TUNNEL_BYTES", str(32 * 1024 * 1024)))
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "30"))
IDLE_TIMEOUT = float(os.environ.get("IDLE_TIMEOUT", "60"))
MAX_TUNNEL_SECONDS = float(os.environ.get("MAX_TUNNEL_SECONDS", "600"))
MAX_PENDING_BYTES = 256 * 1024
_SLOTS = threading.BoundedSemaphore(8)
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _log(message: str) -> None:
    print(f"[research-proxy] {message}", file=sys.stderr, flush=True)


def public_addresses(host: str, port: int) -> list[tuple[int, tuple]]:
    """Resolve a target and require every returned address to be globally routable."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not literal.is_global or literal.is_multicast or literal.is_unspecified:
            raise ValueError("non-public unicast destination")
        return [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, (host, port))]
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("destination resolution failed") from exc
    addresses: list[tuple[int, tuple]] = []
    seen: set[str] = set()
    for family, _socktype, _proto, _canonname, sockaddr in answers:
        raw = sockaddr[0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise ValueError("invalid destination address") from exc
        if not address.is_global or address.is_multicast or address.is_unspecified:
            raise ValueError("non-public unicast destination")
        if raw not in seen:
            addresses.append((family, sockaddr))
            seen.add(raw)
    if not addresses:
        raise ValueError("destination has no public addresses")
    return addresses


def _split_authority(value: str, allowed_port: int) -> tuple[str, int]:
    if not value or "/" in value or "@" in value:
        raise ValueError("invalid authority")
    split = urlsplit(f"//{value}")
    if split.username or split.password or split.path or split.query or split.fragment:
        raise ValueError("invalid authority")
    try:
        host = split.hostname
        port = split.port
    except ValueError as exc:
        raise ValueError("invalid authority") from exc
    if not host or port != allowed_port:
        raise ValueError("destination port is not allowed")
    return host, port


def _http_target(value: str) -> tuple[SplitResult, str, int, str]:
    split = urlsplit(value)
    if split.scheme.lower() != "http" or not split.hostname or split.fragment:
        raise ValueError("absolute HTTP request target required")
    if split.username or split.password:
        raise ValueError("credentials in request target refused")
    try:
        port = split.port or 80
    except ValueError as exc:
        raise ValueError("invalid destination port") from exc
    if port != 80:
        raise ValueError("plain HTTP is allowed only on port 80")
    path = urlunsplit(("", "", split.path or "/", split.query, ""))
    return split, split.hostname, port, path


def _connect_public(host: str, port: int) -> socket.socket:
    addresses = public_addresses(host, port)
    last_error: OSError | None = None
    for family, sockaddr in addresses:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(UPSTREAM_TIMEOUT)
        try:
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise OSError("public destination unreachable") from last_error


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "sahayak-research-proxy"

    def log_message(self, _format: str, *args: object) -> None:
        return

    def _deny(self, status: int, reason: str) -> None:
        body = (reason + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _acquire(self) -> bool:
        if _SLOTS.acquire(blocking=False):
            return True
        self._deny(503, "research proxy capacity exhausted")
        return False

    def do_CONNECT(self) -> None:
        if not self._acquire():
            return
        upstream: socket.socket | None = None
        try:
            host, port = _split_authority(self.path, 443)
            upstream = _connect_public(host, port)
            self.send_response(200, "Connection Established")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            self._relay(upstream)
        except ValueError as exc:
            self._deny(403, str(exc))
        except (OSError, TimeoutError):
            if upstream is None:
                self._deny(502, "public destination unavailable")
        finally:
            if upstream is not None:
                upstream.close()
            self.close_connection = True
            _SLOTS.release()

    def _relay(self, upstream: socket.socket) -> None:
        """Relay with bounded buffers; backpressure must not drop a TLS tunnel."""
        client = self.connection
        client.setblocking(False)
        upstream.setblocking(False)
        started = time.monotonic()
        last_activity = started
        transferred = 0
        sockets = (client, upstream)
        pending = {client: bytearray(), upstream: bytearray()}
        while time.monotonic() - started <= MAX_TUNNEL_SECONDS:
            if time.monotonic() - last_activity > IDLE_TIMEOUT:
                return
            readable = tuple(
                source
                for source in sockets
                if len(pending[upstream if source is client else client]) < MAX_PENDING_BYTES
            )
            writable = tuple(target for target in sockets if pending[target])
            if not readable and not writable:
                return
            ready_read, ready_write, _errors = select.select(
                readable, writable, sockets, min(1.0, IDLE_TIMEOUT)
            )
            for target in ready_write:
                buffer = pending[target]
                try:
                    sent = target.send(buffer)
                except BlockingIOError:
                    continue
                if sent <= 0:
                    return
                del buffer[:sent]
                last_activity = time.monotonic()
            for source in ready_read:
                target = upstream if source is client else client
                try:
                    chunk = source.recv(65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    return
                transferred += len(chunk)
                if transferred > MAX_TUNNEL_BYTES:
                    return
                pending[target].extend(chunk)
                last_activity = time.monotonic()

    def _dispatch_http(self) -> None:
        if not self._acquire():
            return
        conn: HTTPConnection | None = None
        try:
            split, host, port, path = _http_target(self.path)
            addresses = public_addresses(host, port)
            if self.headers.get("Transfer-Encoding"):
                return self._deny(400, "streamed request bodies refused")
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                return self._deny(400, "invalid Content-Length")
            if length < 0 or length > MAX_BODY:
                return self._deny(413, "request body too large")
            body = self.rfile.read(length) if length else b""
            if len(body) != length:
                return self._deny(400, "short request body")
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in _HOP_BY_HOP
                and key.lower() not in {"host", "content-length"}
            }
            headers["Host"] = split.netloc
            headers["Content-Length"] = str(length)
            # Connect to the already validated address, retaining the original
            # Host header. The request cannot redirect us to a private network.
            destination = addresses[0][1][0]
            conn = HTTPConnection(destination, port, timeout=UPSTREAM_TIMEOUT)
            conn.request(self.command, path, body=body or None, headers=headers)
            response = conn.getresponse()
            payload = response.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                return self._deny(502, "response exceeds the configured bound")
            self._send_upstream(response, payload)
        except ValueError as exc:
            self._deny(403, str(exc))
        except (OSError, TimeoutError):
            self._deny(502, "public destination unavailable")
        finally:
            if conn is not None:
                conn.close()
            self.close_connection = True
            _SLOTS.release()

    def _send_upstream(self, response: HTTPResponse, payload: bytes) -> None:
        self.send_response(response.status)
        for key, value in response.getheaders():
            if key.lower() not in _HOP_BY_HOP and key.lower() != "content-length":
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = _dispatch_http
    do_HEAD = _dispatch_http
    do_POST = _dispatch_http


class ResearchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def main() -> int:
    try:
        address = ipaddress.ip_address(LISTEN_HOST)
    except ValueError:
        _log("FATAL: PROXY_LISTEN_HOST must be one explicit interface IP")
        return 2
    if address.is_unspecified or address.is_multicast:
        _log("FATAL: wildcard/multicast listeners are refused")
        return 2
    server = ResearchHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    _log(f"listening on {LISTEN_HOST}:{LISTEN_PORT}; public HTTP and CONNECT/443 only")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
