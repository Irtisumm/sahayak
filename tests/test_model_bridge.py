"""Mock-only tests for the Sahayak Model Bridge (no network, no credentials).

Locks the contract Hermes depends on:
* bearer auth is required on every route;
* only explicitly mapped model ids are served (no implicit routing/fallback);
* max_tokens is clamped and requests are size-capped;
* tool schemas pass through untouched and tool_calls come back verbatim;
* an upstream failure is a SINGLE attempt reported as 502 (no retries).

The upstream is always a fake completer — this file never reaches a provider.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from core.api_budget import Price, RequestBudget
from core.model_bridge import (
    BridgeConfig,
    BridgeError,
    BridgeServer,
    ModelRoute,
    handle_chat,
)


def _config() -> BridgeConfig:
    return BridgeConfig(
        token="test-token",
        max_output_tokens=64,
        budget=RequestBudget(
            max_requests=10,
            max_input_tokens=50_000,
            max_output_tokens=5_000,
            max_cost_usd=0.01,
            deadline_seconds=120.0,
            prices={"qwen3:4b": Price(0.0, 0.0)},
        ),
    )


class _Recorder:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[ModelRoute, int, list[dict[str, Any]] | None]] = []
        self.response = response or {
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        }

    def __call__(
        self,
        route: ModelRoute,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        self.calls.append((route, max_tokens, tools))
        return self.response


def test_unknown_model_is_refused() -> None:
    with pytest.raises(BridgeError) as exc:
        handle_chat(
            {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]},
            _config(),
            _Recorder(),
        )
    assert exc.value.status == 400
    assert "unknown model" in exc.value.message


def test_messages_are_required() -> None:
    with pytest.raises(BridgeError):
        handle_chat({"model": "sahayak-qwen3-4b", "messages": []}, _config(), _Recorder())


def test_max_tokens_is_clamped() -> None:
    rec = _Recorder()
    handle_chat(
        {
            "model": "sahayak-qwen3-4b",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100000,
        },
        _config(),
        rec,
    )
    assert rec.calls[0][1] == 64


def test_tools_pass_through_and_tool_calls_return() -> None:
    calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
        }
    ]
    rec = _Recorder(
        {
            "message": {"role": "assistant", "content": "", "tool_calls": calls},
            "finish_reason": "tool_calls",
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        }
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    out = handle_chat(
        {
            "model": "sahayak-qwen3-4b",
            "messages": [{"role": "user", "content": "read"}],
            "tools": tools,
        },
        _config(),
        rec,
    )
    assert rec.calls[0][2] == tools
    assert out["choices"][0]["message"]["tool_calls"] == calls
    assert out["choices"][0]["finish_reason"] == "tool_calls"


def test_upstream_failure_is_single_attempt() -> None:
    attempts: list[int] = []

    def _boom(
        route: ModelRoute, messages: list[dict[str, Any]], max_tokens: int, tools: Any
    ) -> dict[str, Any]:
        attempts.append(max_tokens)
        raise RuntimeError("provider down")

    with pytest.raises(BridgeError) as exc:
        handle_chat(
            {"model": "sahayak-qwen3-4b", "messages": [{"role": "user", "content": "hi"}]},
            _config(),
            _boom,
        )
    assert exc.value.status == 502
    assert len(attempts) == 1, "the bridge must never retry"
    assert "provider down" not in exc.value.message, "upstream text must not leak"


def test_http_requires_bearer_token() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), BridgeServer(_config(), _Recorder()).make_handler()
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    try:
        body = json.dumps(
            {"model": "sahayak-qwen3-4b", "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        for token, expected in ((None, 401), ("wrong", 401), ("test-token", 200)):
            request = urllib.request.Request(
                f"http://{host}:{port}/v1/chat/completions",
                data=body,
                headers={"Content-Type": "application/json"}
                | ({"Authorization": f"Bearer {token}"} if token else {}),
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    assert response.status == expected
            except urllib.error.HTTPError as exc:
                assert exc.code == expected
    finally:
        server.shutdown()
        server.server_close()


def test_models_endpoint_lists_only_mapped_ids() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), BridgeServer(_config(), _Recorder()).make_handler()
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models",
            headers={"Authorization": "Bearer test-token"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read())
        ids = {item["id"] for item in payload["data"]}
        assert ids == {
            "sahayak-gemini-flash-lite",
            "sahayak-gpt-4o-mini",
            "sahayak-qwen3-4b",
            "sahayak-qwen37-flash",
        }
    finally:
        server.shutdown()
        server.server_close()


def test_bridge_enforces_budget_over_http() -> None:
    """A 3-request authorization yields 3 transmissions and a 429 on the 4th."""
    from core.api_budget import BudgetedCompleter  # noqa: F401 - documented path

    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=100_000,
        max_output_tokens=100_000,
        max_cost_usd=0.01,
        deadline_seconds=30.0,
        prices={"qwen3:4b": Price(0.0, 0.0)},
    )
    rec = _Recorder()
    config = BridgeConfig(token="test-token", max_output_tokens=32, budget=budget)
    server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeServer(config, rec).make_handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    body = json.dumps(
        {"model": "sahayak-qwen3-4b", "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    statuses: list[int] = []
    try:
        for _ in range(4):
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=body,
                headers={"Content-Type": "application/json", "Authorization": "Bearer test-token"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    statuses.append(response.status)
            except urllib.error.HTTPError as exc:
                statuses.append(exc.code)
    finally:
        server.shutdown()
        server.server_close()

    assert statuses == [200, 200, 200, 429]
    assert len(rec.calls) == 3, "the fourth request must not reach the upstream"
