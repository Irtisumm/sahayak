"""Unit tests for the LLM router: thinking strip and local-fallback error surfacing."""

from __future__ import annotations

from types import SimpleNamespace

from core.models.llm_router import LLMClient, _from_response, _strip_thinking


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


async def test_dispatch_records_last_error_and_falls_back_to_fake(settings, monkeypatch) -> None:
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

    result = await client.complete(
        "fast", [{"role": "user", "content": "হ্যালো"}], mode_override="local"
    )

    assert result.model == "fake"
    assert "[fake]" in result.text
    assert client.last_error == "kaboom"
    assert "llm.fallback" in client._warned
