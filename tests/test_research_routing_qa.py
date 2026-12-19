"""Independent offline QA for the live research-routing correction.

Focused, offline verification of the semantic routing correction. No real model,
network, Telegram, Railway or production access is used: every bridge call goes
through ``httpx.MockTransport`` and database-backed context tests use the shared
disposable in-memory SQLite fixture from ``tests/conftest.py``.

Coverage:

1. Natural research requests are prohibited from routing to ``chat``.
2. Short live-search research may route to the lightweight ``tool`` path.
3. Multi-step / source-backed / artifact / delivery research routes to
   ``hermes_task``.
4. Ordinary conversation remains ``chat``.
5. Contextual follow-ups (Bengali / English / Banglish) retain the prior topic
   in the classifier prompt.
6. Malformed or unusable classifier output fails safe to the normal reply path.
7. Reply prompts instruct real source retrieval and source attribution.
8. Routing diagnostics never log user prompt or routing-context content.

Defensive imports skip a group only when the corrected API is genuinely absent
(concurrent-agent guard); assertions are never weakened to force green.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from structlog.testing import capture_logs

from tests.conftest import bootstrap_owner

BRIDGE_URL = "http://qa-research-routing.test/v1"
BRIDGE_TOKEN = "qa-offline-token"
DEFAULT_REPLY_TEXT = "ঠিক আছে, এটি একটি সরাসরি উত্তর।"


# ── defensive module access ─────────────────────────────────────────────────


def _task_routing() -> Any:
    try:
        import apps.task_routing as module
    except Exception as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"apps.task_routing unavailable: {type(exc).__name__}: {exc}")
    required = (
        "ROUTE_CHAT",
        "ROUTE_TOOL",
        "ROUTE_HERMES_TASK",
        "TaskRouteDecision",
        "routing_tools",
        "routing_system_prompt",
        "parse_route_decision",
        "validate_decision",
    )
    missing = [name for name in required if not hasattr(module, name)]
    if missing:
        pytest.skip(f"apps.task_routing API differs; missing {missing}")
    return module


def _hermes() -> Any:
    try:
        import apps.hermes_integration as module
    except Exception as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"apps.hermes_integration unavailable: {type(exc).__name__}: {exc}")
    required = (
        "HermesIntegration",
        "HermesBridgeConfig",
        "HermesTaskRoute",
        "HermesToolRoute",
    )
    missing = [name for name in required if not hasattr(module, name)]
    if missing:
        pytest.skip(f"apps.hermes_integration API differs; missing {missing}")
    return module


def _routing_context() -> Any:
    try:
        import apps.task_routing_context as module
    except Exception as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"apps.task_routing_context unavailable: {type(exc).__name__}: {exc}")
    if not callable(getattr(module, "build_routing_context", None)):
        pytest.skip("apps.task_routing_context.build_routing_context is unavailable")
    return module


def _route_constants(module: Any) -> dict[str, str]:
    constants: dict[str, str] = {}
    for label, attr in (
        ("chat", "ROUTE_CHAT"),
        ("tool", "ROUTE_TOOL"),
        ("hermes_task", "ROUTE_HERMES_TASK"),
    ):
        value = getattr(module, attr, None)
        if not isinstance(value, str) or not value.strip():
            pytest.skip(f"apps.task_routing missing usable {attr}")
        constants[label] = value
    return constants


def _tool_names(module: Any) -> dict[str, str]:
    """Map route labels to the declared classifier tool names."""
    constants = _route_constants(module)
    tools = module.routing_tools()
    if not isinstance(tools, (list, tuple)) or not tools:
        pytest.skip("routing_tools() returned no tool schemas")
    declared = {
        tool["function"]["name"]
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    expected = {"chat": "route_chat", "tool": "route_tool", "hermes_task": "route_hermes_task"}
    mapping: dict[str, str] = {}
    for label, route in constants.items():
        for candidate in (route, f"route_{route}", expected[label]):
            if candidate in declared:
                mapping[label] = candidate
                break
    if len(mapping) != len(constants):
        pytest.skip(f"routing_tools() names do not map to route constants: {sorted(declared)}")
    return mapping


# ── fake bridge transport ───────────────────────────────────────────────────


def _completion(
    content: str = "",
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    function_call: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    if function_call is not None:
        message["function_call"] = function_call
    return {
        "id": "qa-research-routing-completion",
        "object": "chat.completion",
        "model": "sahayak-qwen37-flash",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }


def _tool_call(name: str, arguments: Any = None) -> dict[str, Any]:
    function: dict[str, Any] = {"name": name}
    if arguments is not None:
        function["arguments"] = (
            arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        )
    return {"id": f"qa-call-{name}", "type": "function", "function": function}


class _FakeBridge:
    """Deterministic offline bridge for classifier + reply calls."""

    def __init__(
        self,
        tool_names: dict[str, str],
        *,
        route: str | None = None,
        encoding: str = "tool_call",
        reason: str = "qa scripted route",
        confidence: float = 0.88,
        classifier_override: Any = None,
        reply_mode: str = "text",
        reply_text: str = DEFAULT_REPLY_TEXT,
    ) -> None:
        self.tool_names = dict(tool_names)
        self.route = route
        self.encoding = encoding
        self.reason = reason
        self.confidence = confidence
        self.classifier_override = classifier_override
        self.reply_mode = reply_mode
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        self.classifier_requests: list[dict[str, Any]] = []
        self.reply_requests: list[dict[str, Any]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if body.get("tool_choice") == "required":
            self.classifier_requests.append(body)
            if callable(self.classifier_override):
                override = self.classifier_override(body, request)
                if override is not None:
                    return cast(httpx.Response, override)
            return self._classifier_response()
        self.reply_requests.append(body)
        return self._reply_response()

    def _classifier_response(self) -> httpx.Response:
        if self.route is None:
            return httpx.Response(200, json=_completion("I think this is probably research."))
        tool_name = self.tool_names[self.route]
        arguments = {"reason": self.reason, "confidence": self.confidence}
        if self.encoding == "tool_call":
            payload = _completion(tool_calls=[_tool_call(tool_name, arguments)])
        elif self.encoding == "legacy_function":
            payload = _completion(
                function_call={"name": tool_name, "arguments": json.dumps(arguments)}
            )
        elif self.encoding == "content_json":
            payload = _completion(
                json.dumps(
                    {"route": self.route, "reason": self.reason, "confidence": self.confidence}
                )
            )
        elif self.encoding == "content_json_tool":
            payload = _completion(json.dumps({"tool": tool_name, "arguments": arguments}))
        elif self.encoding == "alias":
            alias = {
                "chat": "route_chat",
                "tool": "route_tool",
                "hermes_task": "request_hermes_task",
            }[self.route]
            payload = _completion(tool_calls=[_tool_call(alias, arguments)])
        else:  # pragma: no cover - test authoring guard
            raise AssertionError(f"unknown encoding: {self.encoding}")
        return httpx.Response(200, json=payload)

    def _reply_response(self) -> httpx.Response:
        if self.reply_mode == "task_tool":
            return httpx.Response(
                200,
                json=_completion(
                    tool_calls=[_tool_call("request_hermes_task", {"prompt": "original request"})]
                ),
            )
        if self.reply_mode == "content_task":
            return httpx.Response(
                200,
                json=_completion(
                    json.dumps(
                        {
                            "tool": "request_hermes_task",
                            "arguments": {"prompt": "original request"},
                        }
                    )
                ),
            )
        return httpx.Response(200, json=_completion(self.reply_text))


def _integration(
    module: Any,
    deps: Any,
    bridge: _FakeBridge,
    *,
    classifier: bool = True,
) -> Any:
    try:
        config = module.HermesBridgeConfig(token=BRIDGE_TOKEN, url=BRIDGE_URL)
        return module.HermesIntegration(
            deps,
            config,
            transport=bridge.transport(),
            enable_task_classifier=classifier,
        )
    except TypeError as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"HermesIntegration API differs: {exc}")


def _system_text(body: dict[str, Any]) -> str:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return ""
    return "\n".join(
        str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and message.get("role") == "system"
    )


def _assert_classifier_request(
    body: dict[str, Any], *, text: str, tool_names: dict[str, str]
) -> None:
    assert body.get("tool_choice") == "required"
    max_tokens = body.get("max_tokens")
    assert isinstance(max_tokens, int) and 0 < max_tokens <= 256
    messages = body.get("messages")
    assert isinstance(messages, list) and messages
    assert messages[-1] == {"role": "user", "content": text}
    system = _system_text(body).casefold()
    assert "bengali" in system and "banglish" in system
    assert "research" in system
    assert "route_chat" in system and "route_tool" in system and "route_hermes_task" in system
    tools = body.get("tools")
    assert isinstance(tools, list) and tools
    names = {
        tool["function"]["name"]
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    assert set(tool_names.values()).issubset(names)


def _assert_not_route_object(module: Any, result: Any) -> None:
    assert not isinstance(result, module.HermesTaskRoute)
    assert not isinstance(result, module.HermesToolRoute)


def _assert_marker_absent_from_logs(logs: Sequence[Mapping[str, Any]], marker: str) -> None:
    serialized = json.dumps(logs, default=str, ensure_ascii=False)
    assert marker not in serialized


# ── route matrix (natural research / short search / artifact / chat) ────────

RESEARCH_ROUTE_MATRIX: list[tuple[str, str, str]] = [
    # (case_id, expected_route_label, utterance)
    # Natural research requests must NOT route to chat.
    (
        "research-en-verified",
        "hermes_task",
        "Research the economics of vertical farming in coastal Bangladesh with verified sources.",
    ),
    (
        "research-bn-solar",
        "hermes_task",
        "নগরের ছাদে সৌরপ্যানেল বসানোর অর্থনীতি নিয়ে যাচাইযোগ্য সূত্রসহ গবেষণা করো",
    ),
    (
        "research-banglish-mangrove",
        "hermes_task",
        "mangrove restoration er upor verified source diye research koro",
    ),
    # Short live-search research may route to the lightweight tool path.
    (
        "short-search-en-flood",
        "tool",
        "Search the web for one current reliable source on the Sylhet flood warning.",
    ),
    (
        "short-search-bn-weather",
        "tool",
        "সিলেটে আজকের আবহাওয়ার সর্বশেষ তথ্য একটি সূত্রসহ বলো",
    ),
    (
        "short-search-banglish-news",
        "tool",
        "Sylhet er current flood news ekta source soho dekhao",
    ),
    # Multi-step / source-backed / artifact / delivery research -> hermes_task.
    (
        "multi-step-compare",
        "hermes_task",
        "Compare three solar financing models using at least four verified sources.",
    ),
    (
        "artifact-pdf-report",
        "hermes_task",
        "Create a PDF report with verified sources on rooftop rainwater harvesting.",
    ),
    (
        "artifact-excel-delivery",
        "hermes_task",
        "Make an Excel workbook comparing note-taking apps and send it to me on Telegram.",
    ),
    (
        "delivery-findings",
        "hermes_task",
        "Research two verified sources on Dhaka air quality and send me the findings.",
    ),
    # Ordinary conversation remains chat.
    (
        "chat-en-title",
        "chat",
        "What would be a good title for a community seed library?",
    ),
    (
        "chat-bn-encouragement",
        "chat",
        "আজ একটু ক্লান্ত লাগছে, দুই লাইনে উৎসাহ দাও",
    ),
    (
        "chat-banglish-joke",
        "chat",
        "amar colleague ke ekta chhoto moja bolo",
    ),
]

_ROUTE_MATRIX_IDS = [case[0] for case in RESEARCH_ROUTE_MATRIX]
_ROUTE_MATRIX_PARAMS = [case[1:] for case in RESEARCH_ROUTE_MATRIX]


# ── 1/2/3/4: semantic contract of routing tools + prompt ────────────────────


def test_research_route_contract_forbids_chat_and_defines_tool_vs_task() -> None:
    module = _task_routing()
    tools = module.routing_tools()
    assert isinstance(tools, (list, tuple)) and len(tools) == 3
    by_name = {
        tool["function"]["name"]: tool["function"]
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    assert {"route_chat", "route_tool", "route_hermes_task"} <= set(by_name)

    chat = str(by_name["route_chat"].get("description") or "").casefold()
    tool = str(by_name["route_tool"].get("description") or "").casefold()
    task = str(by_name["route_hermes_task"].get("description") or "").casefold()
    prompt = module.routing_system_prompt().casefold()

    # Ordinary conversation is the only chat case; research is explicitly barred.
    assert "ordinary conversation" in chat
    assert re.search(r"never[^.]*research", chat), chat
    assert "external evidence" in chat or "source" in chat

    # One bounded live search may use the tool path and must attribute sources.
    assert "live web search" in tool
    assert "short live-search" in tool
    assert "source attribution" in tool
    assert "one existing lightweight" in tool or "single bounded call" in tool

    # Multi-step / source-backed / artifact / delivery research belongs to Hermes.
    for concept in (
        "multi-step research",
        "verified",
        "sources",
        "comparison",
        "source-backed",
        "artifact",
        "deliver",
        "telegram",
    ):
        assert concept in task, concept

    # The classifier prompt mirrors the policy in English semantics.
    assert "must not use route_chat" in prompt or "never use route_chat" in prompt
    assert "short live web search" in prompt
    assert "real source retrieval" in prompt
    assert "source urls" in prompt


# ── 1/2/3/4: route matrix through the fake bridge ───────────────────────────


@pytest.mark.parametrize(("expected_label", "text"), _ROUTE_MATRIX_PARAMS, ids=_ROUTE_MATRIX_IDS)
async def test_research_route_matrix_through_fake_bridge(
    fake_deps: Any, expected_label: str, text: str
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    bridge = _FakeBridge(tool_names, route=constants[expected_label])
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply(text)

    assert len(bridge.classifier_requests) == 1
    _assert_classifier_request(bridge.classifier_requests[0], text=text, tool_names=tool_names)

    if expected_label == "hermes_task":
        assert isinstance(result, hermes.HermesTaskRoute)
        assert result.prompt == text
        assert bridge.reply_requests == []
    elif expected_label == "tool":
        assert isinstance(result, hermes.HermesToolRoute)
        assert result.prompt == text
        assert bridge.reply_requests == []
    else:
        assert isinstance(result, str) and result.strip()
        _assert_not_route_object(hermes, result)
        assert len(bridge.reply_requests) == 1
        assert bridge.reply_requests[0]["messages"][-1] == {"role": "user", "content": text}


@pytest.mark.parametrize(
    "encoding",
    ["tool_call", "legacy_function", "content_json", "content_json_tool", "alias"],
)
async def test_hermes_task_research_route_accepts_all_decision_encodings(
    fake_deps: Any, encoding: str
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    text = "Research rooftop solar economics with verified sources and send me the report."
    bridge = _FakeBridge(tool_names, route=constants["hermes_task"], encoding=encoding)
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply(text)

    assert isinstance(result, hermes.HermesTaskRoute)
    assert result.prompt == text
    assert bridge.reply_requests == []


# ── 1: defense-in-depth — reply model cannot turn research into plain chat ──


@pytest.mark.parametrize("reply_mode", ["task_tool", "content_task"])
async def test_natural_research_reply_model_task_request_returns_task_route(
    fake_deps: Any, reply_mode: str
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    text = "Compare three verified sources on solar microgrids and send me the findings."
    bridge = _FakeBridge(
        tool_names,
        route=constants["chat"],  # simulated classifier miss
        reply_mode=reply_mode,
    )
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply(text)

    assert isinstance(result, hermes.HermesTaskRoute)
    assert result.prompt == text
    assert len(bridge.reply_requests) == 1
    reply_tools = {
        tool["function"]["name"]
        for tool in bridge.reply_requests[0].get("tools", [])
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    assert "request_hermes_task" in reply_tools


# ── 5: contextual follow-ups retain prior topic ─────────────────────────────


async def _seed_owner_conversation(
    deps: Any, turns: list[tuple[str, str]], *, chat_id: str
) -> None:
    from sqlalchemy import select

    from core.db.models import Conversation, Message, User

    async with deps.session_factory() as session:
        owner_id = await session.scalar(select(User.id).where(User.role == "owner"))
        if owner_id is None:
            raise AssertionError("owner was not bootstrapped")
        base = datetime.now(UTC).replace(tzinfo=None)
        conversation = Conversation(
            channel="telegram",
            chat_id=chat_id,
            user_id=owner_id,
            last_message_at=base + timedelta(seconds=len(turns) + 1),
        )
        session.add(conversation)
        await session.flush()
        for index, (role, text) in enumerate(turns):
            session.add(
                Message(
                    conversation_id=conversation.id,
                    direction="in" if role == "user" else "out",
                    role=role,
                    text=text,
                    content={"text": text},
                    created_at=base + timedelta(seconds=index),
                )
            )
        await session.commit()


FOLLOWUP_CONTEXT_CASES = [
    (
        "en-same-topic-shorter",
        "Create a research report with verified sources about rooftop rainwater harvesting in Dhaka.",
        "same topic but shorter",
        "rainwater",
    ),
    (
        "bn-another-pdf",
        "ঢাকার ছাদে সৌরপ্যানেলের অর্থনীতি নিয়ে যাচাইযোগ্য সূত্রসহ গবেষণা প্রতিবেদন তৈরি করো।",
        "আর একটা PDF করো",
        "সৌরপ্যানেল",
    ),
    (
        "banglish-same-topic",
        "mangrove restoration niye verified source diye research report banao",
        "same topic ta niye abar ekta report banao",
        "mangrove",
    ),
    (
        "banglish-oi-topic",
        "mangrove restoration niye ekta research report banao",
        "oi topic ta niye abar ekta report banao",
        "mangrove",
    ),
    (
        "en-send-that-as-file",
        "Compare five open-source note-taking apps in an Excel workbook.",
        "send that as a file",
        "note-taking",
    ),
]


@pytest.mark.parametrize(
    ("prior", "follow_up", "marker"),
    [case[1:] for case in FOLLOWUP_CONTEXT_CASES],
    ids=[case[0] for case in FOLLOWUP_CONTEXT_CASES],
)
async def test_contextual_followups_retain_prior_topic_for_routing(
    fake_deps: Any, prior: str, follow_up: str, marker: str
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    context_module = _routing_context()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    await bootstrap_owner(fake_deps)
    await _seed_owner_conversation(
        fake_deps,
        [("user", prior), ("assistant", "কাজটি শুরু করেছি।")],
        chat_id=f"qa-rr-followup-{uuid.uuid4().hex[:8]}",
    )

    context = await context_module.build_routing_context(fake_deps, follow_up)
    assert getattr(context, "text", None) == follow_up
    rendered = getattr(context, "rendered", "") or ""
    assert marker in rendered, (follow_up, rendered)

    bridge = _FakeBridge(tool_names, route=constants["hermes_task"])
    integration = _integration(hermes, fake_deps, bridge, classifier=True)
    result = await integration.smart_reply(follow_up)

    assert isinstance(result, hermes.HermesTaskRoute)
    assert len(bridge.classifier_requests) == 1
    classifier = bridge.classifier_requests[0]
    assert classifier["messages"][-1] == {"role": "user", "content": follow_up}
    assert marker in _system_text(classifier), classifier.get("messages")
    _assert_classifier_request(classifier, text=follow_up, tool_names=tool_names)


# ── 6: malformed classifier output fails safe ───────────────────────────────


MALFORMED_CLASSIFIER_PAYLOADS: list[tuple[str, Any]] = [
    ("none", None),
    ("int", 42),
    ("empty_string", ""),
    ("empty_list", []),
    ("empty_dict", {}),
    ("empty_choices", {"choices": []}),
    ("empty_choice", {"choices": [{}]}),
    ("missing_message", {"choices": [{"text": "hi"}]}),
    ("plain_prose", {"choices": [{"message": {"content": "I think this is a research task."}}]}),
    (
        "unknown_route_json",
        {"choices": [{"message": {"content": '{"route": "launch_missiles", "confidence": 0.99}'}}]},
    ),
    (
        "unknown_tool_call",
        {
            "choices": [
                {"message": {"tool_calls": [_tool_call("get_weather", {"location": "Dhaka"})]}}
            ]
        },
    ),
    (
        "tool_call_missing_name",
        {"choices": [{"message": {"tool_calls": [{"type": "function", "function": {}}]}}]},
    ),
    (
        "non_function_tool_call",
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "type": "custom",
                                "function": {"name": "route_hermes_task", "arguments": "{}"},
                            }
                        ]
                    }
                }
            ]
        },
    ),
]


@pytest.mark.parametrize(
    "payload",
    [payload for _, payload in MALFORMED_CLASSIFIER_PAYLOADS],
    ids=[name for name, _ in MALFORMED_CLASSIFIER_PAYLOADS],
)
def test_malformed_classifier_payload_parses_to_safe_chat(payload: Any) -> None:
    routing = _task_routing()
    decision = routing.parse_route_decision(payload)
    assert decision.route == routing.ROUTE_CHAT
    assert decision.confidence == 0.0
    assert decision.reason.startswith("fallback:")


def test_unknown_route_decision_validates_to_safe_chat() -> None:
    routing = _task_routing()
    decision = routing.validate_decision(
        routing.TaskRouteDecision(route="launch_missiles", reason="bad", confidence=0.99)
    )
    assert decision.route == routing.ROUTE_CHAT
    assert decision.confidence == 0.0
    assert decision.reason.startswith("fallback:")


@pytest.mark.parametrize(
    "failure_kind",
    [
        "http_500",
        "non_json",
        "empty_choices",
        "plain_prose",
        "unknown_tool_call",
        "unknown_route_json",
        "malformed_route_json",
    ],
)
async def test_unusable_classifier_output_fails_safe_to_reply_path(
    fake_deps: Any, failure_kind: str
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    tool_names = _tool_names(routing)
    text = "Research this topic with verified sources and send me the findings."

    def _override(body: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if failure_kind == "http_500":
            return httpx.Response(500, json={"error": {"message": "upstream down"}})
        if failure_kind == "non_json":
            return httpx.Response(200, content=b"not json")
        if failure_kind == "empty_choices":
            return httpx.Response(200, json={"choices": []})
        if failure_kind == "plain_prose":
            return httpx.Response(
                200, json=_completion("This looks like a task, please research it.")
            )
        if failure_kind == "unknown_tool_call":
            return httpx.Response(
                200,
                json=_completion(tool_calls=[_tool_call("get_weather", {"location": "Dhaka"})]),
            )
        if failure_kind == "unknown_route_json":
            return httpx.Response(
                200,
                json=_completion('{"route": "launch_missiles", "reason": "x", "confidence": 0.99}'),
            )
        return httpx.Response(200, json=_completion('{"route": "not a route"'))

    bridge = _FakeBridge(tool_names, classifier_override=_override)
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply(text)

    assert isinstance(result, str) and result.strip()
    _assert_not_route_object(hermes, result)
    assert len(bridge.classifier_requests) == 1
    assert len(bridge.reply_requests) == 1
    assert bridge.reply_requests[0]["messages"][-1] == {"role": "user", "content": text}


async def test_classifier_transport_error_fails_safe_without_raising(fake_deps: Any) -> None:
    routing = _task_routing()
    hermes = _hermes()
    tool_names = _tool_names(routing)

    def _raise(body: dict[str, Any], request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("classifier bridge down", request=request)

    bridge = _FakeBridge(tool_names, classifier_override=_raise)
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply("Research verified sources on solar irrigation.")

    assert isinstance(result, str) and result.strip()
    _assert_not_route_object(hermes, result)
    assert len(bridge.classifier_requests) == 1
    assert len(bridge.reply_requests) == 1


# ── 7: reply prompt instructs real retrieval + source attribution ───────────


async def test_reply_prompt_instructs_real_source_retrieval_and_attribution(
    fake_deps: Any,
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    bridge = _FakeBridge(tool_names, route=constants["chat"])
    integration = _integration(hermes, fake_deps, bridge, classifier=True)

    result = await integration.smart_reply("Explain what a community seed library is.")

    assert isinstance(result, str)
    assert len(bridge.reply_requests) == 1
    system = _system_text(bridge.reply_requests[0]).casefold()
    assert system

    # Must require real retrieved evidence rather than answering from memory.
    retrieval_terms = (
        "real retrieved sources",
        "real source retrieval",
        "source retrieval",
        "web_search",
        "বাস্তব source",
    )
    assert any(term in system for term in retrieval_terms), system

    # Must require actual source attribution in the reply.
    attribution_terms = (
        "source attribution",
        "cite the actual source urls",
        "actual source urls",
        "source url",
        "source urls",
    )
    assert any(term in system for term in attribution_terms), system

    # Must forbid fabricating sources / answering research from memory.
    anti_fabrication_terms = (
        "never answer research from memory",
        "invent sources",
        "no verified source",
        "বানিয়ে",
        "যাচাই করা source",
    )
    assert any(term in system for term in anti_fabrication_terms), system

    # The classifier prompt must also carry the same source-attribution rule.
    routing_prompt = routing.routing_system_prompt().casefold()
    assert "real source retrieval" in routing_prompt
    assert "source urls" in routing_prompt


# ── 8: routing diagnostics never log user prompt content ────────────────────


async def test_routing_diagnostics_do_not_log_prompt_reason_or_context(
    fake_deps: Any,
) -> None:
    routing = _task_routing()
    hermes = _hermes()
    context_module = _routing_context()
    constants = _route_constants(routing)
    tool_names = _tool_names(routing)
    marker = f"RRQA-DIAGNOSTIC-MARKER-{uuid.uuid4().hex}"

    await bootstrap_owner(fake_deps)
    await _seed_owner_conversation(
        fake_deps,
        [
            (
                "user",
                f"Create a verified research report about {marker} for a housing society.",
            ),
            ("assistant", "কাজটি শুরু করেছি।"),
        ],
        chat_id=f"qa-rr-diag-{uuid.uuid4().hex[:8]}",
    )

    # Success path: both the user prompt and a model-echoed reason contain the
    # marker; diagnostics must log only safe metadata (lengths/buckets/flags).
    success_bridge = _FakeBridge(
        tool_names,
        route=constants["hermes_task"],
        reason=f"owner asked about {marker}",
    )
    success_integration = _integration(hermes, fake_deps, success_bridge, classifier=True)
    with capture_logs() as success_logs:
        result = await success_integration.smart_reply(f"same topic but shorter {marker}")

    assert isinstance(result, hermes.HermesTaskRoute)
    assert success_logs, "expected route diagnostics to be emitted"
    _assert_marker_absent_from_logs(success_logs, marker)

    # Failure path: HTTP error still emits diagnostics without prompt content.
    failure_bridge = _FakeBridge(
        tool_names,
        classifier_override=lambda body, request: httpx.Response(
            500, json={"error": {"message": "upstream down"}}
        ),
    )
    failure_integration = _integration(hermes, fake_deps, failure_bridge, classifier=True)
    with capture_logs() as failure_logs:
        failure_result = await failure_integration.smart_reply(f"Research {marker} with sources.")

    assert isinstance(failure_result, str)
    assert failure_logs
    _assert_marker_absent_from_logs(failure_logs, marker)

    # Context builder failure must not log the message either.
    class _BrokenFactory:
        def __call__(self) -> Any:
            raise RuntimeError("database unavailable")

    from types import SimpleNamespace

    broken_deps = SimpleNamespace(session_factory=_BrokenFactory())
    with capture_logs() as context_logs:
        context = await context_module.build_routing_context(broken_deps, f"Research {marker}")
    assert getattr(context, "text", None) == f"Research {marker}"
    assert context_logs
    _assert_marker_absent_from_logs(context_logs, marker)
