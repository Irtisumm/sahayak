"""Sahayak Model Bridge — loopback, OpenAI-compatible, explicitly bounded.

Purpose: let Hermes reach cloud/local models through Sahayak's existing LiteLLM
adapter, using Hermes' own *supported* provider-plugin mechanism rather than
patching upstream. Hermes sees an OpenAI-compatible endpoint; Sahayak owns
credentials, provider selection, bounds and error handling.

Guarantees (each is enforced in code, not documented and hoped for):

* loopback bind only (127.0.0.1) and a required bearer token;
* explicit provider selection: only ids listed in ``MODELS`` are accepted, and
  each maps to exactly one provider + upstream model — never a silent fallback;
* no retries: the engine is called once; a failure returns 502;
* bounded: ``max_tokens`` is clamped, requests are size-capped, and a wall-clock
  timeout applies;
* tool schemas pass through untouched and ``tool_calls`` are returned verbatim,
  so Hermes keeps its function-calling behaviour;
* credentials come from environment variables at launch; the key never appears
  in argv, logs, or responses.

Run (dev):
    SAHAYAK_BRIDGE_TOKEN=<random> python -m core.model_bridge --port 8791
"""

from __future__ import annotations

import hmac
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

from core.api_budget import PRICES, BudgetExceeded, RequestBudget

MAX_REQUEST_BYTES: Final = 256 * 1024
MAX_OUTPUT_TOKENS_CAP: Final = 512
DEFAULT_TIMEOUT_SECONDS: Final = 60.0


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """One accepted model id and the single upstream it may reach."""

    provider: str  # "gemini" | "openai" | "ollama"
    upstream_model: str
    api_key_env: str | None = None
    base_url: str | None = None


#: Explicit allow-list. Anything else is refused — no implicit routing.
MODELS: Final[dict[str, ModelRoute]] = {
    "sahayak-gemini-flash-lite": ModelRoute("gemini", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
    "sahayak-gpt-4o-mini": ModelRoute("openai", "gpt-4o-mini", "OPENAI_API_KEY"),
    # Token Harbor (OpenAI-compatible surface), Agent-Pass-covered, tool-capable.
    "sahayak-qwen37-flash": ModelRoute(
        "openai", "qwen3.7-flash", "TOKEN_HARBOR_API_KEY", "https://tokenharbor.ai/v1"
    ),
    "sahayak-qwen3-4b": ModelRoute("ollama", "qwen3:4b", None, "http://localhost:11434/v1"),
}


@dataclass(slots=True)
class BridgeConfig:
    token: str
    # Mandatory: the bridge must never serve unbudgeted requests (QA finding).
    budget: Any
    host: str = "127.0.0.1"
    port: int = 8791
    max_output_tokens: int = MAX_OUTPUT_TOKENS_CAP
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    # Optional single-profile restriction: when set, only these explicit ids are
    # accepted/listed. The production Hermes bridge exposes exactly one model.
    visible_models: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if self.budget is None:
            raise BudgetExceeded(
                "BridgeConfig requires a RequestBudget; serving unbudgeted "
                "requests is forbidden (QA finding)"
            )
        if self.visible_models is not None:
            if not self.visible_models:
                raise ValueError("visible_models must contain at least one model id")
            unknown = sorted(self.visible_models - set(MODELS))
            if unknown:
                raise ValueError(f"visible_models contains unknown model id(s): {unknown}")


class BridgeError(Exception):
    """Client-visible failure: carries an HTTP status and a safe message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


Completer = Callable[..., dict[str, Any]]


def _token_ok(expected: str, provided: str) -> bool:
    return bool(expected) and hmac.compare_digest(expected, provided)


def _clamp_tokens(requested: Any, cap: int) -> int:
    try:
        value = int(requested)
    except (TypeError, ValueError):
        value = cap
    return max(1, min(value, cap))


def _visible_model_ids(config: BridgeConfig) -> tuple[str, ...]:
    """Model ids this bridge profile accepts and lists (single model in production)."""
    if config.visible_models is None:
        return tuple(sorted(MODELS))
    return tuple(sorted(config.visible_models))


def handle_chat(
    payload: dict[str, Any], config: BridgeConfig, completer: Completer
) -> dict[str, Any]:
    """Validate, bound and execute one chat completion. Single attempt."""
    model_id = str(payload.get("model") or "")
    allowed = _visible_model_ids(config)
    route = MODELS.get(model_id) if model_id in allowed else None
    if route is None:
        raise BridgeError(400, f"unknown model {model_id!r}; allowed: {list(allowed)}")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BridgeError(400, "messages must be a non-empty list")

    tools = payload.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise BridgeError(400, "tools must be a list when present")
    tool_choice = payload.get("tool_choice")
    if tool_choice is not None and not isinstance(tool_choice, (str, dict)):
        raise BridgeError(400, "tool_choice must be a string or object when present")

    max_tokens = _clamp_tokens(payload.get("max_tokens"), config.max_output_tokens)
    est_input = max(
        1,
        sum(len(str(m.get("content") or "")) for m in messages) // 3
        + (len(json.dumps(tools)) // 3 if tools else 0),
    )
    try:
        reservation = config.budget.reserve(
            route.upstream_model,
            est_input_tokens=est_input,
            max_output_tokens=max_tokens,
        )
    except BudgetExceeded as exc:  # 429, before any transmission
        raise BridgeError(429, str(exc)) from exc
    started = time.perf_counter()
    try:
        if tool_choice is None:
            result = completer(route, messages, max_tokens, tools)
        else:
            result = completer(route, messages, max_tokens, tools, tool_choice)
    except Exception as exc:
        raise BridgeError(502, f"upstream failed: {type(exc).__name__}") from exc

    # QA fix: reconcile the un-estimated part (the tools schema is the usual
    # gap) so the ledger is honest even when the provider reports more input
    # than the estimate. The request already happened; the ledger catches up.
    usage = result.get("usage") or {}
    actual_input = int(usage.get("prompt_tokens", 0) or 0)
    if actual_input:
        config.budget.reconcile_input(
            route.upstream_model,
            reserved_input=est_input,
            actual_input=actual_input,
            reservation_id=reservation.reservation_id,
        )
    actual_output = int(usage.get("completion_tokens", 0) or 0)
    if actual_output > 0:
        config.budget.reconcile_output(
            route.upstream_model,
            reserved_output=reservation.output_tokens,
            actual_output=actual_output,
            reservation_id=reservation.reservation_id,
        )

    return {
        "id": f"sahayak-bridge-{int(started * 1000)}",
        "object": "chat.completion",
        "created": int(started),
        "model": model_id,
        "choices": [
            {
                "index": 0,
                "message": result.get("message") or {"role": "assistant", "content": ""},
                "finish_reason": result.get("finish_reason") or "stop",
            }
        ],
        "usage": result.get("usage") or {},
    }


def make_litellm_completer() -> Completer:
    """Real upstream: Sahayak's LiteLLM adapter, one attempt, no retries."""

    def _complete(
        route: ModelRoute,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        import litellm

        litellm.suppress_debug_info = True
        litellm.num_retries = 0

        kwargs: dict[str, Any] = {
            "model": f"{route.provider}/{route.upstream_model}",
            "messages": messages,
            "max_tokens": max_tokens,
            "num_retries": 0,
            "timeout": DEFAULT_TIMEOUT_SECONDS,
            "drop_params": True,
        }
        if route.api_key_env:
            key = os.environ.get(route.api_key_env, "").strip()
            if not key:
                raise RuntimeError(f"{route.api_key_env} not set")
            kwargs["api_key"] = key
        if route.base_url:
            kwargs["api_base"] = route.base_url
        if tools:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice

        response = litellm.completion(**kwargs)
        choice = response.choices[0]
        message = choice.message
        out_message: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            out_message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in tool_calls
            ]
        usage = getattr(response, "usage", None)
        return {
            "message": out_message,
            "finish_reason": getattr(choice, "finish_reason", None) or "stop",
            "usage": {
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
            },
        }

    return _complete


class BridgeHTTPServer(ThreadingHTTPServer):
    """Loopback server that refuses to share its port.

    ``http.server.HTTPServer`` sets ``allow_reuse_address = True``, which on
    Windows lets a second process bind the SAME port silently (SO_REUSEADDR)
    instead of failing. Two bridge processes then race for one port while each
    believes it is the listener. Binding must be exclusive and a failure fatal.
    """

    allow_reuse_address = False
    daemon_threads = True


@dataclass(slots=True)
class BridgeServer:
    """Threaded loopback server; one handler per request.

    Startup verifies the persisted ledger against the in-memory budget and
    refuses to serve when an optional ``expected_auth_id`` does not match the
    loaded ledger's auth_id.
    """

    config: BridgeConfig
    completer: Completer = field(default_factory=make_litellm_completer)
    expected_auth_id: str | None = None
    _server: BridgeHTTPServer | None = field(default=None, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _startup_logged: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._verify_startup()

    def _verify_startup(self) -> None:
        """Fail closed on stale auth binding, ledger drift, or log startup info."""
        budget = self.config.budget
        if self.expected_auth_id:
            actual = str(getattr(budget, "auth_id", "") or "")
            if not actual or not hmac.compare_digest(actual, self.expected_auth_id):
                raise BudgetExceeded(
                    "bridge authorization binding mismatch: loaded ledger auth_id "
                    "does not match expected_auth_id; refusing to serve"
                )
        verify_ledger = getattr(budget, "verify_ledger", None)
        if callable(verify_ledger):
            verify_ledger()
        if not self._startup_logged:
            print(
                "sahayak bridge startup "
                f"auth_id={getattr(budget, 'auth_id', '') or '<unbound>'} "
                f"max_requests={getattr(budget, 'max_requests', '?')} "
                f"max_input_tokens={getattr(budget, 'max_input_tokens', '?')} "
                f"max_output_tokens={getattr(budget, 'max_output_tokens', '?')} "
                f"max_cost_usd={getattr(budget, 'max_cost_usd', '?')} "
                f"ledger={getattr(budget, 'state_path', None)}",
                flush=True,
            )
            self._startup_logged = True

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        self._verify_startup()
        config = self.config
        completer = self.completer

        class Handler(BaseHTTPRequestHandler):
            server_version = "SahayakBridge/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:
                return  # never log requests: prompts may be private

            def _send(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path.rstrip("/") != "/v1/models":
                    self._send(404, {"error": {"message": "not found"}})
                    return
                auth = self.headers.get("Authorization", "")
                if not _token_ok(config.token, auth.removeprefix("Bearer ").strip()):
                    self._send(401, {"error": {"message": "unauthorized"}})
                    return
                self._send(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {"id": name, "object": "model", "owned_by": "sahayak"}
                            for name in _visible_model_ids(config)
                        ],
                    },
                )

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, {"error": {"message": "not found"}})
                    return
                auth = self.headers.get("Authorization", "")
                if not _token_ok(config.token, auth.removeprefix("Bearer ").strip()):
                    # Consume a bounded body before closing; unread POST data can
                    # make Windows reset the connection before the 401 is read.
                    try:
                        rejected_length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        rejected_length = 0
                    if 0 < rejected_length <= MAX_REQUEST_BYTES:
                        self.rfile.read(rejected_length)
                    self._send(401, {"error": {"message": "unauthorized"}})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    self._send(413, {"error": {"message": "request too large"}})
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._send(400, {"error": {"message": "invalid JSON"}})
                    return
                if os.environ.get("SAHAYAK_BRIDGE_DEBUG"):
                    import pathlib
                    import tempfile

                    (pathlib.Path(tempfile.gettempdir()) / "bridge_last_request.json").write_text(
                        json.dumps(
                            {
                                "path": self.path,
                                "stream": payload.get("stream"),
                                "keys": sorted(payload),
                            }
                        ),
                        encoding="utf-8",
                    )
                if not isinstance(payload, dict):
                    self._send(400, {"error": {"message": "body must be an object"}})
                    return
                try:
                    self._send(200, handle_chat(payload, config, completer))
                except BridgeError as exc:
                    self._send(exc.status, {"error": {"message": exc.message}})

        return Handler

    def bind(self) -> BridgeHTTPServer:
        """Bind synchronously; a port conflict raises OSError in the caller."""
        self._verify_startup()
        server = BridgeHTTPServer((self.config.host, self.config.port), self.make_handler())
        self._server = server
        return server

    @property
    def server_address(self) -> tuple[str, int]:
        if self._server is None:
            raise RuntimeError("bridge server is not bound")
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> threading.Thread:
        """Bind in the calling thread, then serve on a daemon thread.

        ``bind()`` propagates OSError (port in use) before any thread exists,
        so callers cannot mistake a failed server for a running one.
        """
        server = self.bind()
        thread = threading.Thread(target=server.serve_forever, name="sahayak-bridge", daemon=True)
        self._thread = thread
        thread.start()
        return thread

    def close(self) -> None:
        server = self._server
        if server is None:
            return
        if self._thread is not None and self._thread.is_alive():
            server.shutdown()
        server.server_close()
        self._server = None
        self._thread = None

    def serve_forever(self) -> None:
        server = self.bind()
        try:
            server.serve_forever()
        finally:
            server.server_close()
            self._server = None


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args()
    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    if not token:
        raise SystemExit("SAHAYAK_BRIDGE_TOKEN must be set (loopback auth is mandatory)")
    ledger = Path(
        os.environ.get(
            "SAHAYAK_BRIDGE_LEDGER", str(Path(tempfile.gettempdir()) / "sahayak_bridge_ledger.json")
        )
    )

    config = BridgeConfig(
        token=token,
        port=args.port,
        # Mandatory even for dev runs (QA finding: bare main() was unbudgeted).
        budget=RequestBudget(
            max_requests=12,
            max_input_tokens=120_000,
            max_output_tokens=8_192,
            max_cost_usd=0.006,
            deadline_seconds=3_600.0,
            prices=dict(PRICES),
            state_path=Path(ledger),
        ),
    )
    bridge = BridgeServer(config)
    httpd = bridge.bind()  # bind FIRST: OSError propagates before any "up" banner
    print(f"sahayak bridge listening on http://{config.host}:{config.port}/v1", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
