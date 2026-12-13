"""Unit tests for the LLM router: thinking strip and local-fallback error surfacing."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace

import httpx
import pytest

from core.models.llm_router import LLMClient, LLMUnavailable, _from_response, _strip_thinking


def test_strip_thinking_removes_block_and_trailing_newline() -> None:
    assert _strip_thinking("<think>reasoning</think>Hello") == "Hello"
    assert _strip_thinking("<think>line one\nline two</think>\nHello") == "Hello"


def test_strip_thinking_removes_multiple_blocks() -> None:
    assert _strip_thinking("<think>a</think>Hello<think>b</think>!") == "Hello!"


def test_strip_thinking_is_a_noop_without_blocks() -> None:
    assert _strip_thinking("Hello world") == "Hello world"


def test_strip_thinking_handles_empty_and_whitespace() -> None:
    assert _strip_thinking("") == ""
    assert _strip_thinking("  \n ") == ""
    assert _strip_thinking("<think>x</think>") == ""


def test_from_response_strips_thinking_blocks() -> None:
    response = SimpleNamespace(
        model="ollama_chat/qwen3:4b",
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="   <think>r</think>\nহ্যালো, কেমন আছেন?  ")
            )
        ],
        usage=SimpleNamespace(prompt_tokens=17, completion_tokens=9),
    )

    model, text, input_tokens, output_tokens = _from_response(response)

    assert model == "ollama_chat/qwen3:4b"
    assert text == "হ্যালো, কেমন আছেন?"
    assert (input_tokens, output_tokens) == (17, 9)


async def test_live_failure_raises_unavailable_and_records_last_error(
    settings, monkeypatch
) -> None:

    overridden = settings.model_copy(
        update={"llm_mode": "fake", "llm_model_cloud": None, "openrouter_api_key": ""}
    )
    client = LLMClient(overridden)

    async def _true() -> bool:
        return True

    async def _boom(provider, alias, messages, max_tokens):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(client, "_local_available", _true)
    monkeypatch.setattr(client, "_retry", _boom)

    with pytest.raises(LLMUnavailable):
        await client.complete("fast", [{"role": "user", "content": "হ্যালো"}], mode_override="local")

    assert client.last_error == "kaboom"
    assert "llm.fallback" in client._warned


async def test_explicit_fake_mode_still_returns_fake(settings) -> None:
    """``llm_mode=fake`` remains the deterministic unit-test path."""
    overridden = settings.model_copy(update={"llm_mode": "fake"})
    client = LLMClient(overridden)
    result = await client.complete("fast", [{"role": "user", "content": "হ্যালো"}])
    assert result.model == "fake"
    assert "[fake]" in result.text


def _ollama_mock(handler: Callable[[int], httpx.Response], settings):
    """Build an LLMClient over a scripted Ollama transport, capturing chat payloads.

    ``handler`` is invoked once per POST /api/chat (1-based). The GET /api/tags
    availability probe is answered automatically with 200 so that
    ``_local_available`` succeeds and the chat call is reached.
    """
    chat_payloads: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        chat_payloads.append(json.loads(request.read().decode("utf-8")))
        return handler(len(chat_payloads))

    client = LLMClient(settings, transport=httpx.MockTransport(_handler))
    return client, chat_payloads


async def test_local_completion_requests_thinking_and_discards_reasoning(settings) -> None:
    """Regression (2026-12-12 live bug): this Ollama build returns reasoning in
    a separate ``thinking`` field only when ``think:true`` is requested — with
    ``think:false`` it fused untagged reasoning into ``content`` and the bot
    replied with English reasoning. The router must ask for thinking, then
    return ONLY ``content``."""

    def handler(n: int) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "qwen3:4b",
                "message": {
                    "role": "assistant",
                    "content": "আমি সাহায়ক।",
                    "thinking": "Okay, the user asked who I am. Reply in Bengali briefly.",
                },
                "done_reason": "stop",
                "prompt_eval_count": 11,
                "eval_count": 24,
            },
        )

    client, requests = _ollama_mock(handler, settings)
    result = await client.complete(
        "fast", [{"role": "user", "content": "তুমি কে?"}], mode_override="local"
    )

    assert len(requests) == 1
    assert requests[0]["think"] is True
    assert requests[0]["options"]["num_predict"] == 800 + 512  # answer headroom
    assert result.text == "আমি সাহায়ক।"  # never the reasoning
    assert "Okay" not in result.text
    assert result.model == settings.llm_model_fast


async def test_local_completion_retries_without_think_flag_when_rejected(settings) -> None:
    """A non-thinking local model (e.g. gemma3) answers 400 to ``think:true``;
    the router must retry without the flag instead of failing over to fake."""

    def handler(n: int) -> httpx.Response:
        if n == 1:
            return httpx.Response(400, json={"error": "model does not support thinking"})
        return httpx.Response(
            200,
            json={
                "model": "gemma3:4b",
                "message": {"role": "assistant", "content": "নমস্কার!"},
                "done_reason": "stop",
                "prompt_eval_count": 8,
                "eval_count": 4,
            },
        )

    client, requests = _ollama_mock(handler, settings)
    result = await client.complete(
        "fast", [{"role": "user", "content": "হ্যালো"}], mode_override="local"
    )

    assert len(requests) == 2
    assert requests[0].get("think") is True
    assert "think" not in requests[1]
    assert result.text == "নমস্কার!"
