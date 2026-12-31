"""Integration gates for ``apps.hermes_integration.HermesIntegration``.

No real inference: every test uses an ``httpx.MockTransport`` as the bridge.
The disposable lifecycle harness (same as the live pipeline tests) supplies the
Deps instance, an owner, a conversation and durable memory rows.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio

from apps import hermes_integration as hermes_module
from apps.hermes_integration import (
    DEFAULT_BRIDGE_MODEL,
    MEMORY_CONTEXT_HEADER,
    HermesBridgeConfig,
    HermesIntegration,
    HermesTaskRoute,
    HermesToolRoute,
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


def _task_tool_bridge(captured: list[dict[str, Any]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "request_hermes_task",
                                        "arguments": '{"prompt":"original request"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    return httpx.MockTransport(handler)


def _task_content_bridge(captured: list[dict[str, Any]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=_completion(
                '{"tool": "request_hermes_task", "arguments": {"prompt": "original request"}}'
            ),
        )

    return httpx.MockTransport(handler)


def _integration(
    harness: LifecycleHarness, transport: httpx.AsyncBaseTransport
) -> HermesIntegration:
    return HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=transport,
        enable_task_classifier=False,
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
    assert isinstance(reply, str)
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

    assert isinstance(reply, str)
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
        assert isinstance(reply, str)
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

    assert isinstance(reply, str)
    assert "64" in reply


def test_supervisor_loopback_cloud_env_enables_bridge_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scrubbed app child can resolve the supervisor-injected loopback bridge."""
    for name in (
        "SAHAYAK_BRIDGE_TOKEN",
        "SAHAYAK_BRIDGE_URL",
        "SAHAYAK_BRIDGE_MODEL",
        "LLM_CLOUD_API_KEY",
        "LLM_CLOUD_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "http://127.0.0.1:8791/v1")
    monkeypatch.setenv("LLM_CLOUD_API_KEY", "qa-only-loopback-bridge-token")

    config = HermesBridgeConfig.from_env()

    assert config.token == "qa-only-loopback-bridge-token"
    assert config.url == "http://127.0.0.1:8791/v1"


def test_remote_provider_cloud_env_is_never_promoted_to_bridge_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider endpoint/key must not become the app's bridge credential."""
    for name in ("SAHAYAK_BRIDGE_TOKEN", "SAHAYAK_BRIDGE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "https://tokenharbor.invalid/v1")
    monkeypatch.setenv("LLM_CLOUD_API_KEY", "qa-only-provider-key")

    config = HermesBridgeConfig.from_env()

    assert config.token == ""
    assert config.url == "http://127.0.0.1:8791/v1"


def test_loopback_cloud_fallback_requires_v1_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loopback URL without the bridge API path is not accepted."""
    for name in ("SAHAYAK_BRIDGE_TOKEN", "SAHAYAK_BRIDGE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_CLOUD_BASE_URL", "http://127.0.0.1:8791")
    monkeypatch.setenv("LLM_CLOUD_API_KEY", "qa-only-loopback-bridge-token")

    config = HermesBridgeConfig.from_env()

    assert config.token == ""


async def test_bridge_failure_without_deterministic_match_returns_notice(
    harness: LifecycleHarness,
) -> None:
    """A non-deterministic message still gets a safe reply when the bridge is down."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bridge is down", request=request)

    integration = _integration(harness, httpx.MockTransport(handler))

    reply = await integration.smart_reply("Tell me something interesting about penguins.")

    assert isinstance(reply, str)
    assert reply.strip() != ""


async def test_model_tool_call_routes_natural_request_to_hermes(
    harness: LifecycleHarness,
) -> None:
    """The task-routing tool returns a route using the owner's original text."""
    captured: list[dict[str, Any]] = []
    integration = _integration(harness, _task_tool_bridge(captured))
    request = "Please research this with verified sources and send me a PDF."

    result = await integration.smart_reply(request)

    assert result == HermesTaskRoute(prompt=request)
    body = captured[0]
    tool_names = [tool["function"]["name"] for tool in body["tools"]]
    assert "request_hermes_task" in tool_names
    assert body["tool_choice"] == "auto"
    assert body["messages"][-1]["content"] == request


async def test_model_content_json_routes_natural_request_to_hermes(
    harness: LifecycleHarness,
) -> None:
    """Models that emit the task protocol as content still reach Hermes."""
    captured: list[dict[str, Any]] = []
    integration = _integration(harness, _task_content_bridge(captured))
    request = "Please research this and send me the findings."

    result = await integration.smart_reply(request)

    assert result == HermesTaskRoute(prompt=request)


def _classifier_tool_response(tool: str, arguments: str = "{}") -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "route-call",
                            "type": "function",
                            "function": {"name": tool, "arguments": arguments},
                        }
                    ],
                }
            }
        ]
    }


def _classifier_bridge(captured: list[dict[str, Any]], *, tool: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_classifier_tool_response(tool))

    return httpx.MockTransport(handler)


def _routing_bridge(
    captured: list[dict[str, Any]],
    *,
    classifier_tool: str,
    classifier_arguments: str = "{}",
    reply: str = "স্বাভাবিক উত্তর",
) -> httpx.MockTransport:
    """Bridge that answers classifier calls and normal chat replies distinctly."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if body.get("tool_choice") == "required":
            return httpx.Response(
                200, json=_classifier_tool_response(classifier_tool, classifier_arguments)
            )
        return httpx.Response(200, json=_completion(reply))

    return httpx.MockTransport(handler)


async def test_task_classifier_routes_natural_request_before_reply(
    harness: LifecycleHarness,
) -> None:
    """A model classifier can select Hermes work before normal inference."""
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_classifier_bridge(captured, tool="request_hermes_task"),
    )
    request = "Please research this and send me the findings."

    result = await integration.smart_reply(request)

    assert result == HermesTaskRoute(prompt=request)
    body = captured[0]
    assert body["tool_choice"] == "required"
    assert {tool["function"]["name"] for tool in body["tools"]} == {
        "route_chat",
        "route_tool",
        "route_hermes_task",
    }
    assert len(captured) == 1


async def test_task_classifier_lets_ordinary_conversation_reply_normally(
    harness: LifecycleHarness,
) -> None:
    """A chat classification falls through to the normal bridge reply."""
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_classifier_bridge(captured, tool="route_chat"),
    )

    result = await integration.smart_reply("Tell me a short joke about penguins.")

    assert isinstance(result, str)
    assert result.strip() != ""
    assert len(captured) == 2
    assert captured[0]["tool_choice"] == "required"


# ── semantic research routing + safe fallbacks ──────────────────────────────


@pytest.mark.parametrize(
    ("request_text", "tool_name", "expected_cls"),
    [
        (
            "Please research the benefits of using SQLite for small applications and send me the findings.",
            "route_hermes_task",
            HermesTaskRoute,
        ),
        (
            "Please research the benefits of using SQLite for small applications and send me the findings.",
            "route_tool",
            HermesToolRoute,
        ),
        (
            "Please research recent peer-reviewed evidence about using SQLite in small applications "
            "and send me what you find.",
            "route_hermes_task",
            HermesTaskRoute,
        ),
    ],
    ids=["natural-research-hermes", "natural-research-tool", "verified-sources-hermes"],
)
async def test_natural_research_never_routes_to_chat(
    harness: LifecycleHarness,
    request_text: str,
    tool_name: str,
    expected_cls: type,
) -> None:
    """Research/evidence requests return a tool or Hermes route, never plain chat."""
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(captured, classifier_tool=tool_name),
    )

    result = await integration.smart_reply(request_text)

    assert isinstance(result, expected_cls)
    assert not isinstance(result, str)
    assert result.prompt == request_text
    assert len(captured) == 1
    assert captured[0]["tool_choice"] == "required"
    system = captured[0]["messages"][0]["content"].casefold()
    assert "must not use route_chat" in system
    assert "real source retrieval" in system


async def test_research_requiring_verified_sources_is_never_chat(
    harness: LifecycleHarness,
) -> None:
    request_text = (
        "Please research recent peer-reviewed evidence about using SQLite in small applications "
        "and send me what you find."
    )
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(captured, classifier_tool="route_hermes_task"),
    )

    result = await integration.smart_reply(request_text)

    assert result == HermesTaskRoute(prompt=request_text)
    assert not isinstance(result, str)
    assert len(captured) == 1


@pytest.mark.parametrize(
    "utterance",
    [
        "What time is it?",
        "What's the temperature in Cumilla right now?",
        "What is 6*7?",
    ],
    ids=["time", "weather", "calculator"],
)
async def test_time_weather_calculator_route_to_registry_tool(
    harness: LifecycleHarness, utterance: str
) -> None:
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(captured, classifier_tool="route_tool"),
    )

    result = await integration.smart_reply(utterance)

    assert result == HermesToolRoute(prompt=utterance)
    assert len(captured) == 1
    assert captured[0]["tool_choice"] == "required"


async def test_ordinary_chat_stays_chat_and_carries_source_attribution_rule(
    harness: LifecycleHarness,
) -> None:
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(
            captured, classifier_tool="route_chat", reply="আমি ভালো আছি, ধন্যবাদ।"
        ),
    )

    result = await integration.smart_reply("How are you today?")

    assert result == "আমি ভালো আছি, ধন্যবাদ।"
    assert len(captured) == 2
    assert captured[0]["tool_choice"] == "required"
    # The classifier already resolved this ordinary message to chat, so the
    # reply pass runs without the task tool (single routing decision).
    assert "tools" not in captured[1] and "tool_choice" not in captured[1]
    system = captured[1]["messages"][0]["content"]
    assert "SOURCE ATTRIBUTION" in system
    assert "source URLs" in system
    assert "routing decision has already been made upstream" in system


async def test_contextual_followup_reaches_classifier_with_bounded_context(
    harness: LifecycleHarness,
) -> None:
    await harness.send(
        "Create a PDF report about rooftop rainwater harvesting for a housing society."
    )
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(captured, classifier_tool="route_hermes_task"),
    )
    follow_up = "same topic but shorter"

    result = await integration.smart_reply(follow_up)

    assert result == HermesTaskRoute(prompt=follow_up)
    assert len(captured) == 1
    system = captured[0]["messages"][0]["content"]
    assert "rainwater" in system.casefold()
    assert captured[0]["messages"][-1] == {"role": "user", "content": follow_up}


@pytest.mark.parametrize(
    "failure_kind",
    [
        "plain_prose",
        "unknown_tool_call",
        "invalid_route_json",
        "empty_choices",
        "http_500",
        "non_json_body",
    ],
)
async def test_malformed_classifier_output_falls_back_safely_to_chat(
    harness: LifecycleHarness, failure_kind: str
) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if body.get("tool_choice") != "required":
            return httpx.Response(200, json=_completion("নিরাপদ উত্তর"))
        if failure_kind == "plain_prose":
            return httpx.Response(200, json=_completion("I think this might be a research task."))
        if failure_kind == "unknown_tool_call":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "unknown",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if failure_kind == "invalid_route_json":
            return httpx.Response(
                200, json=_completion('{"route": "launch_missiles", "confidence": 0.9}')
            )
        if failure_kind == "empty_choices":
            return httpx.Response(200, json={"choices": []})
        if failure_kind == "http_500":
            return httpx.Response(500, json={"error": {"message": "upstream down"}})
        return httpx.Response(200, content=b"not-json")

    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=httpx.MockTransport(handler),
    )

    result = await integration.smart_reply("Please research this and send me the findings.")

    assert result == "নিরাপদ উত্তর"
    assert len(captured) == 2
    assert captured[0]["tool_choice"] == "required"


async def test_route_decision_diagnostics_are_content_free(
    harness: LifecycleHarness, monkeypatch: Any
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    class _Recorder:
        def info(self, event: str, **kwargs: Any) -> None:
            events.append((event, kwargs))

        def warning(self, event: str, **kwargs: Any) -> None:
            events.append((event, kwargs))

    monkeypatch.setattr(hermes_module, "log", _Recorder())
    request_text = "Please research the benefits of SQLite and send me the findings."
    reason = "private reason marker: research with verified sources"
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(
            captured,
            classifier_tool="route_hermes_task",
            classifier_arguments=json.dumps({"reason": reason, "confidence": 0.92}),
        ),
    )

    result = await integration.smart_reply(request_text)

    assert result == HermesTaskRoute(prompt=request_text)
    route_events = [fields for event, fields in events if event == "hermes.route_decision"]
    assert len(route_events) == 1
    fields = route_events[0]
    assert fields["route"] == "hermes_task"
    assert fields["confidence_bucket"] == "high"
    assert fields["reason_chars"] == len(reason)
    assert isinstance(fields["context_present"], bool)
    assert set(fields) == {"route", "confidence_bucket", "reason_chars", "context_present"}
    serialized = json.dumps(fields, ensure_ascii=False)
    assert request_text not in serialized
    assert reason not in serialized


def test_chat_system_prompt_requires_real_source_retrieval_and_attribution() -> None:
    prompt_path = Path(__file__).resolve().parents[1] / "prompts" / "chat_system.yaml"
    text = prompt_path.read_text(encoding="utf-8")
    assert "source retrieval" in text
    assert "source URL" in text
    assert "মেমোরি থেকে উত্তর দিও না" in text


async def test_chat_classification_reply_pass_cannot_escalate_to_task(
    harness: LifecycleHarness,
) -> None:
    """Production incident 2026-12-21 (movie suggestion): the classifier said
    `chat`, but the reply pass still offered request_hermes_task and the model
    escalated a conversational request into a Sandbox worker task. The routing
    decision is now made once: a chat-classified reply runs WITHOUT the task
    tool, and a stray tool_calls payload can no longer escalate."""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if body.get("tool_choice") == "required":
            return httpx.Response(200, json=_classifier_tool_response("route_chat"))
        # Even if the reply model ignores the missing tool and emits the task
        # protocol anyway, the single-routing-decision gate must not escalate.
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-stray",
                                    "type": "function",
                                    "function": {
                                        "name": "request_hermes_task",
                                        "arguments": '{"prompt":"movie suggestion"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=httpx.MockTransport(handler),
        enable_task_classifier=True,
    )

    result = await integration.smart_reply("আমার জন্য একটা মুভি সাজেক্ট করো তো")

    assert isinstance(result, str)
    assert not isinstance(result, HermesTaskRoute)
    assert len(captured) == 2
    _classifier_body, reply_body = captured
    assert reply_body.get("tools") is None and "tool_choice" not in reply_body
    assert "request_hermes_task" not in json.dumps(reply_body)
    system_text = reply_body["messages"][0]["content"]
    assert "routing decision has already been made upstream" in system_text


@pytest.mark.parametrize(
    ("classifier_tool", "expected_route"),
    [("route_chat", "reply"), ("route_hermes_task", "task")],
)
async def test_hermes_uses_one_active_provider_selection_for_all_bridge_calls(
    harness: LifecycleHarness,
    classifier_tool: str,
    expected_route: str,
) -> None:
    selection_id = "provider-test-1"

    class Selector:
        def __init__(self) -> None:
            self.selection_reads = 0
            self.validations: list[str] = []

        async def load_active_selection(self) -> str:
            self.selection_reads += 1
            return selection_id

        async def select_active(self, provider_id: str) -> object:
            self.validations.append(provider_id)
            return object()

    selector = Selector()
    cast(Any, harness.deps).provider_selector = selector
    captured: list[dict[str, Any]] = []
    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=_routing_bridge(captured, classifier_tool=classifier_tool),
    )

    result = await integration.smart_reply("Please research and send me the findings.")

    assert selector.selection_reads == 1
    assert selector.validations == [selection_id]
    assert all(body["selection_id"] == selection_id for body in captured)
    if expected_route == "task":
        assert result == HermesTaskRoute(
            prompt="Please research and send me the findings.", selection_id=selection_id
        )
        assert len(captured) == 1
    else:
        assert isinstance(result, str)
        assert len(captured) == 2


async def test_hermes_does_not_call_bridge_when_active_selection_is_invalid(
    harness: LifecycleHarness,
) -> None:
    class Selector:
        async def load_active_selection(self) -> str:
            return "missing-provider"

        async def select_active(self, provider_id: str) -> None:
            return None

    cast(Any, harness.deps).provider_selector = Selector()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_completion("unexpected"))

    integration = HermesIntegration(
        harness.deps,
        HermesBridgeConfig(token=TOKEN, url=BRIDGE_URL),
        transport=httpx.MockTransport(handler),
    )

    await integration.smart_reply("Please research and send me the findings.")

    assert calls == []
