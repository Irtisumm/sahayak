"""Integration gates for ``apps.hermes_integration.HermesIntegration``.

No real inference: every test uses an ``httpx.MockTransport`` as the bridge.
The disposable lifecycle harness (same as the live pipeline tests) supplies the
Deps instance, an owner, a conversation and durable memory rows.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest_asyncio

from apps.hermes_integration import (
    DEFAULT_BRIDGE_MODEL,
    MEMORY_CONTEXT_HEADER,
    HermesBridgeConfig,
    HermesIntegration,
)
from apps.integration_demo import OBSERVATORY_VALUE, LifecycleHarness

TOKEN = "test-bridge-token"
BRIDGE_URL = "http://bridge.test/v1"


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> AsyncIterator[LifecycleHarness]:
    instance = LifecycleHarness(tmp_path / "hermes_integration.db")
    await instance.start()
    try:
        yield instance
    finally:
        await instance.close()


def _completion(reply: str) -> dict[str, Any]:
    return {
        "id": "sahayak-bridge-test",
        "object": "chat.completion",
        "model": DEFAULT_BRIDGE_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _capturing_bridge(
    captured: list[dict[str, Any]], *, reply: str = "ব্রিজ থেকে উত্তর"
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(200, json=_completion(reply))

    return httpx.MockTransport(handler)


def _integration(
    harness: LifecycleHarness, transport: httpx.AsyncBaseTransport
) -> HermesIntegration:
    return HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=transport,
    )


async def test_smart_reply_injects_memory_context_and_returns_model_text(
    harness: LifecycleHarness,
) -> None:
    """The model reply is returned; the request carries memory + bearer auth."""
    await harness.send(f"My observatory is {OBSERVATORY_VALUE}")
    captured: list[dict[str, Any]] = []
    integration = _integration(harness, _capturing_bridge(captured, reply="আপনার মানমন্দির Vela-101।"))

    reply = await integration.smart_reply("What is my observatory?")

    assert reply == "আপনার মানমন্দির Vela-101।"
    assert len(captured) == 1
    request = captured[0]
    assert request["url"] == f"{BRIDGE_URL}/chat/completions"
    assert request["authorization"] == f"Bearer {TOKEN}"
    body = request["body"]
    assert body["model"] == DEFAULT_BRIDGE_MODEL
    assert body["messages"][-1] == {"role": "user", "content": "What is my observatory?"}
    system = body["messages"][0]["content"]
    assert MEMORY_CONTEXT_HEADER in system
    assert f"- observatory = {OBSERVATORY_VALUE}" in system


async def test_memory_context_is_owner_scoped_and_absent_when_irrelevant(
    harness: LifecycleHarness,
) -> None:
    """No matching fact means no memory block; unrelated facts are not injected."""
    await harness.send(f"My observatory is {OBSERVATORY_VALUE}")
    captured: list[dict[str, Any]] = []
    integration = _integration(harness, _capturing_bridge(captured))

    await integration.smart_reply("Tell me a short joke about penguins.")

    system = captured[0]["body"]["messages"][0]["content"]
    assert MEMORY_CONTEXT_HEADER not in system
    assert OBSERVATORY_VALUE not in system


async def test_fallback_to_deterministic_pipeline_on_connection_error(
    harness: LifecycleHarness,
) -> None:
    """A refused connection never raises; the deterministic calculator answers."""
    attempted = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempted["count"] += 1
        raise httpx.ConnectError("bridge is down", request=request)

    integration = _integration(harness, httpx.MockTransport(handler))

    reply = await integration.smart_reply("What is 6*7?")

    assert attempted["count"] == 1
    assert "42" in reply


async def test_fallback_recalls_memory_when_bridge_is_unreachable(
    harness: LifecycleHarness,
) -> None:
    """Connection error falls back to deterministic recall with stored facts."""
    await harness.send(f"My observatory is {OBSERVATORY_VALUE}")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bridge is down", request=request)

    integration = _integration(harness, httpx.MockTransport(handler))

    reply = await integration.smart_reply("What is my observatory?")

    assert OBSERVATORY_VALUE in reply


async def test_fallback_on_non_200_unauthorized_and_empty_completion(
    harness: LifecycleHarness,
) -> None:
    """HTTP errors and empty completions all fail open, never crash."""

    def _run(handler: Any) -> HermesIntegration:
        return _integration(harness, httpx.MockTransport(handler))

    unauthorized = _run(lambda request: httpx.Response(401, json={"error": {"message": "nope"}}))
    empty = _run(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": ""}}]}
        )
    )
    bad_json = _run(lambda request: httpx.Response(200, content=b"not json"))

    for integration in (unauthorized, empty, bad_json):
        reply = await integration.smart_reply("What is 6*7?")
        assert "42" in reply


async def test_missing_token_falls_back_without_calling_the_bridge(
    harness: LifecycleHarness,
) -> None:
    """No configured bearer token => deterministic path, zero network calls."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("bridge must not be called without a token")

    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token="", url=BRIDGE_URL),
        transport=httpx.MockTransport(handler),
    )

    reply = await integration.smart_reply("What is 8*8?")

    assert "64" in reply


async def test_bridge_failure_without_deterministic_match_returns_notice(
    harness: LifecycleHarness,
) -> None:
    """A non-deterministic message still gets a safe reply when the bridge is down."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bridge is down", request=request)

    integration = _integration(harness, httpx.MockTransport(handler))

    reply = await integration.smart_reply("Tell me something interesting about penguins.")

    assert reply.strip() != ""
