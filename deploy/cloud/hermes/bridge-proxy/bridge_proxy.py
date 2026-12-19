#!/usr/bin/env python3
"""Authenticated, deny-by-default forwarding to the Sahayak Model Bridge.

The worker reaches this listener only through the internal Docker network. The
proxy also lives only on that network and forwards to the fixed host-gateway
listener; controlled public-web research uses the separate bounded research
proxy. No upstream provider credential enters either the worker or this proxy.

Security policy (deny by default) — every request must pass ALL of:
  1. Method is exactly POST or GET. Anything else -> 405. (No CONNECT, no
     HEAD/OPTIONS/PUT/DELETE/PATCH/TRACE — this is not a general forwarder.)
  2. Path starts with the literal prefix "/v1/". Anything else -> 404.
  3. No path traversal: the DECODED path must not contain ".." and must not
     contain "//" (which some servers interpret as scheme-relative authority).
     The decode is applied iteratively so `%252e%252e` -> `%2e%2e` -> `..` is
     caught too. Rejecting on the raw path alone is NOT sufficient: `%2e%2e`
     and `%2f%2f` are forwarded verbatim and decoded by the upstream.
  4. The request must carry `Authorization: Bearer <WORKER_TOKEN>` where
     <WORKER_TOKEN> is compared with hmac.compare_digest. Missing/mismatched
     -> 401. The proxy NEVER forwards a client-supplied Authorization header;
     it always re-stamps the upstream Authorization with UPSTREAM_TOKEN.
  5. Request body is capped at MAX_BODY bytes (Content-Length checked up front,
     and the streamed read is capped too) -> 413 if exceeded.

Two distinct tokens (credential separation)
-------------------------------------------
  WORKER_TOKEN    — presented BY the worker TO this proxy (inbound auth).
  UPSTREAM_TOKEN  — stamped BY this proxy TOWARD the real bridge (outbound).
The worker never learns UPSTREAM_TOKEN, so a worker compromise cannot exfiltrate
the real bridge credential: it can only ever present its own WORKER_TOKEN, and
the proxy alone holds the upstream secret. The proxy refuses to start unless
BOTH are set (and distinct); there is no fall-through to a shared default.

Listen surface
--------------
The listener binds an EXPLICIT interface IP, not 0.0.0.0. It must be the proxy's
address on `hermes-internal` (e.g. 172.19.0.2), so the port is reachable ONLY
from that internal network and NOT from the default docker bridge. Binding
0.0.0.0 (or a wildcard/empty host) is refused at start-up. If the container is
created before its internal-network IP is known, use PROXY_LISTEN_HOST=<ip>.

The upstream target host is a hard-coded env literal (`UPSTREAM_HOST`), NOT
taken from the request. The client cannot influence where the proxy connects:
there is no absolute-URI request-target parsing and no Host-header-based routing.
Any client-supplied `Host` header is ignored (the upstream Host is set from
UPSTREAM_HOST). This is what prevents the proxy being a general-purpose
forwarder. The env is fixed at container creation — a process in the worker
container cannot mutate another container's environment.

Env:
  WORKER_TOKEN      (required) bearer token the WORKER must present inbound.
  UPSTREAM_TOKEN    (required) bearer token stamped upstream toward the bridge.
  PROXY_LISTEN_HOST (required) explicit interface IP to bind (NO wildcard).
  UPSTREAM_HOST     default "172.30.0.1"
  UPSTREAM_PORT     default "8791"
  PROXY_LISTEN_PORT default "8791"
  MAX_BODY          default 262144 (256 KiB, matching the real bridge)
  MAX_RESPONSE      default 4194304 (4 MiB)
  UPSTREAM_TIMEOUT  default 120 (seconds, per connection; covers bridge thinking calls)
"""

from __future__ import annotations

import hmac
import http.client
import ipaddress
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
UPSTREAM_TOKEN = os.environ.get("UPSTREAM_TOKEN", "")
UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "host.docker.internal")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "8791"))
LISTEN_HOST = os.environ.get("PROXY_LISTEN_HOST", "").strip()
LISTEN_PORT = int(os.environ.get("PROXY_LISTEN_PORT", "8791"))
MAX_BODY = int(os.environ.get("MAX_BODY", str(256 * 1024)))
MAX_RESPONSE = int(os.environ.get("MAX_RESPONSE", str(4 * 1024 * 1024)))
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "120"))

# --- Security allowlists (single source of truth) -------------------------
ALLOWED_METHODS = frozenset({"POST", "GET"})
PATH_PREFIX = "/v1/"
# --------------------------------------------------------------------------


def validated_listen_host(value: str) -> str:
    """Require one explicit, non-wildcard, non-multicast interface address."""
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError as exc:
        raise ValueError("PROXY_LISTEN_HOST must be one explicit interface IP") from exc
    if address.is_unspecified or address.is_multicast:
        raise ValueError("PROXY_LISTEN_HOST refuses wildcard/multicast listeners")
    return str(address)


# Hop-by-hop headers that must not be forwarded (RFC 7230 6.1).
HOP_BY_HOP = frozenset(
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


def log(*a: object) -> None:
    print("[bridge-proxy]", *a, file=sys.stderr, flush=True)


def _fully_decode(path: str) -> str:
    """Decode percent-escapes to a fixed point (bounded), for traversal checks.

    Single unquote is not enough: `%252e%252e` decodes once to `%2e%2e`, which a
    second decode turns into `..`. We iterate until stable (or a small cap) so
    the decoded form is what the UPSTREAM would ultimately see.
    """
    seen = path
    for _ in range(5):
        nxt = unquote(seen)
        if nxt == seen:
            break
        seen = nxt
    return seen


def _path_is_traversal(decoded: str) -> bool:
    return ".." in decoded or "//" in decoded


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hermes-bridge-proxy"

    # --- helpers ---------------------------------------------------------
    def _deny(self, code: int, reason: str) -> None:
        # Request targets and queries can contain sensitive task material.
        log(f"DENY {code} {self.command} :: {reason}")
        body = (reason + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Never keep the connection alive on a denial.
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _check_auth(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        presented = header[len("Bearer ") :]
        # Compare against the WORKER credential only. UPSTREAM_TOKEN is never
        # accepted inbound (credential separation).
        return bool(WORKER_TOKEN) and hmac.compare_digest(presented, WORKER_TOKEN)

    # --- request handling ------------------------------------------------
    def _dispatch(self) -> None:
        # 1. method allowlist
        if self.command not in ALLOWED_METHODS:
            return self._deny(405, f"method {self.command} not allowed (POST/GET only)")

        # 2. path allowlist. Reject absolute-URI request-targets outright
        #    (e.g. "GET http://other-host/v1/x HTTP/1.1"): a forwarder that
        #    honours a client-supplied authority is a general proxy. We only
        #    ever accept an origin-form path beginning with PATH_PREFIX.
        split = urlsplit(self.path)
        if split.scheme or split.netloc or split.fragment:
            return self._deny(400, "absolute-URI request-target rejected (origin-form only)")
        raw_path = split.path
        upstream_target = raw_path + (f"?{split.query}" if split.query else "")
        if not raw_path.startswith(PATH_PREFIX):
            return self._deny(404, f"path not in allowlist (must start with {PATH_PREFIX})")
        # Traversal check runs on the DECODED path (raw check alone is bypassable
        # via %2e%2e / %2f%2f, which the upstream would decode).
        decoded_path = _fully_decode(raw_path)
        if _path_is_traversal(decoded_path):
            return self._deny(404, "path traversal / double-slash rejected (post-decode)")

        # 3. bearer token (inbound WORKER credential)
        if not self._check_auth():
            return self._deny(401, "missing or invalid bearer token")

        # 4. body cap (declared + streamed)
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            return self._deny(400, "bad Content-Length")
        if length < 0 or length > MAX_BODY:
            return self._deny(413, f"body too large (> {MAX_BODY} bytes)")
        body = b""
        if length:
            body = self.rfile.read(length)
            if len(body) != length:
                return self._deny(400, "short body")

        # 5. forward. Host/port come ONLY from env — never from the request.
        fwd_headers = {}
        for key, value in self.headers.items():
            lk = key.lower()
            if lk in HOP_BY_HOP or lk in ("host", "content-length", "authorization"):
                continue
            fwd_headers[key] = value
        # Re-stamp upstream auth with the OUTBOUND credential (never the
        # client-supplied one, never the inbound WORKER_TOKEN).
        fwd_headers["Authorization"] = f"Bearer {UPSTREAM_TOKEN}"
        if body:
            fwd_headers["Content-Length"] = str(len(body))

        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(
                UPSTREAM_HOST, UPSTREAM_PORT, timeout=UPSTREAM_TIMEOUT
            )
            conn.request(self.command, upstream_target, body=body or None, headers=fwd_headers)
            resp = conn.getresponse()
            payload = resp.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                return self._deny(502, "upstream response exceeds the configured bound")
        except Exception as exc:
            return self._deny(502, f"upstream error: {type(exc).__name__}")
        finally:
            if conn is not None:
                conn.close()

        self.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP or key.lower() == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True
        log(f"FWD {self.command} -> {UPSTREAM_HOST}:{UPSTREAM_PORT} [{resp.status}]")

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch
    do_PATCH = _dispatch
    do_OPTIONS = _dispatch
    do_TRACE = _dispatch

    def do_CONNECT(self) -> None:
        # Explicitly refuse tunneling (this is not an HTTP proxy).
        self._deny(405, "CONNECT not allowed (no tunneling)")

    def do_HEAD(self) -> None:
        self._deny(405, "method HEAD not allowed (POST/GET only)")

    def log_message(self, *args) -> None:  # silence default stderr spam
        pass


def main() -> int:
    # Refuse to run without BOTH credentials: no shared/default token, and the
    # inbound and outbound credentials must differ (no accidental reuse).
    if not WORKER_TOKEN:
        log("FATAL: WORKER_TOKEN is not set; refusing to start")
        return 2
    if not UPSTREAM_TOKEN:
        log("FATAL: UPSTREAM_TOKEN is not set; refusing to start")
        return 2
    if hmac.compare_digest(WORKER_TOKEN, UPSTREAM_TOKEN):
        log("FATAL: WORKER_TOKEN and UPSTREAM_TOKEN must be distinct; refusing to start")
        return 2
    try:
        listen_host = validated_listen_host(LISTEN_HOST)
    except ValueError as exc:
        log(f"FATAL: {exc}; refusing to start")
        return 2
    log(
        f"listening {LISTEN_HOST}:{LISTEN_PORT} -> "
        f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}{PATH_PREFIX}* "
        f"(methods={'|'.join(sorted(ALLOWED_METHODS))}, max_body={MAX_BODY})"
    )
    server = ThreadingHTTPServer((listen_host, LISTEN_PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
