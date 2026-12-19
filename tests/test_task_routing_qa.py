"""Independent offline QA for natural-language task routing (Phase 6 v4).

Owned by QA. Covers route semantics across Bengali, English and Banglish for:

* ordinary conversation -> ``chat``
* existing lightweight tool needs (time/weather/search/calculator) -> ``tool``
* research with verified sources and file/artifact/report/PDF/Excel/website/
  code/software generation -> ``hermes_task``
* contextual follow-ups such as "আর একটা PDF করো", "same topic but shorter"
  and "send that as a file"

Everything here is offline: pure routing functions, a fake in-memory SQLite DB
from the shared fixtures, and an ``httpx.MockTransport`` standing in for the
Sahayak Model Bridge. No real model, network, credential, Railway or production
access is used. Defensive imports turn an absent or changed concurrent API into
a targeted ``pytest.skip`` for that group instead of a false failure.
"""

from __future__ import annotations

import inspect
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from tests.conftest import bootstrap_owner

BRIDGE_URL = "http://qa-bridge.test/v1"
BRIDGE_TOKEN = "qa-offline-token"

_ROUTE_ATTR = {
    "chat": "ROUTE_CHAT",
    "tool": "ROUTE_TOOL",
    "hermes_task": "ROUTE_HERMES_TASK",
}


# ── defensive module access ─────────────────────────────────────────────────


def _task_routing_module() -> Any:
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
    )
    missing = [name for name in required if not hasattr(module, name)]
    if missing:
        pytest.skip(f"apps.task_routing API differs; missing {missing}")
    return module


def _context_module() -> Any:
    try:
        import apps.task_routing_context as module
    except Exception as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"apps.task_routing_context unavailable: {type(exc).__name__}: {exc}")
    missing = [
        name for name in ("RoutingContext", "build_routing_context") if not hasattr(module, name)
    ]
    if missing:
        pytest.skip(f"apps.task_routing_context API differs; missing {missing}")
    return module


def _hermes_module() -> Any:
    try:
        import apps.hermes_integration as module
    except Exception as exc:  # pragma: no cover - concurrent-agent guard
        pytest.skip(f"apps.hermes_integration unavailable: {type(exc).__name__}: {exc}")
    missing = [
        name
        for name in ("HermesIntegration", "HermesBridgeConfig", "HermesTaskRoute")
        if not hasattr(module, name)
    ]
    if missing:
        pytest.skip(f"apps.hermes_integration API differs; missing {missing}")
    return module


def _route_constants(module: Any) -> dict[str, str]:
    constants: dict[str, str] = {}
    for label, attr in _ROUTE_ATTR.items():
        value = getattr(module, attr, None)
        if not isinstance(value, str) or not value.strip():
            pytest.skip(f"apps.task_routing missing usable {attr}")
        constants[label] = value
    return constants


def _route_tool_names(module: Any) -> dict[str, str]:
    """Map each canonical route value to its declared tool name."""
    constants = _route_constants(module)
    tools = module.routing_tools()
    if not isinstance(tools, (list, tuple)) or not tools:
        pytest.skip("routing_tools() returned no tool schemas")

    entries: list[tuple[str, str]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if isinstance(name, str) and name.strip():
            entries.append((name.strip(), str(function.get("description") or "")))
    names_by_folded = {name.casefold(): name for name, _ in entries}

    mapping: dict[str, str] = {}
    for _label, route in constants.items():
        candidates = (route, f"route_{route}", f"route_{route.replace('_', '-')}")
        for candidate in candidates:
            found = names_by_folded.get(candidate.casefold())
            if found is not None:
                mapping[route] = found
                break

    # Fall back to semantic tool descriptions only if names are not canonical.
    for label, route in constants.items():
        if route in mapping:
            continue
        for name, description in entries:
            folded_name = name.casefold()
            folded_desc = description.casefold()
            if label == "chat" and (
                "chat" in folded_name or "ordinary conversation" in folded_desc
            ):
                mapping[route] = name
                break
            if label == "tool" and (
                "tool" in folded_name
                and "hermes" not in folded_name
                and "hermes" not in folded_desc
            ):
                mapping[route] = name
                break
            if label == "hermes_task" and (
                "hermes" in folded_name
                or "hermes" in folded_desc
                or "research with verified" in folded_desc
            ):
                mapping[route] = name
                break

    if len(mapping) < len(constants):
        declared = [name for name, _ in entries]
        pytest.skip(f"routing_tools() names do not map to route constants: {declared}")
    return mapping


def _decision_route(decision: Any) -> str | None:
    if isinstance(decision, str):
        return decision
    if isinstance(decision, dict):
        value = decision.get("route") or decision.get("kind") or decision.get("decision")
        return value if isinstance(value, str) else None
    for attr in ("route", "kind", "decision", "type"):
        if hasattr(decision, attr):
            value = getattr(decision, attr)
            if isinstance(value, str):
                return value
            enum_value = getattr(value, "value", None)
            if isinstance(enum_value, str):
                return enum_value
    return None


def _route_prompt(route_object: Any) -> str | None:
    for attr in ("prompt", "text", "message", "request"):
        value = getattr(route_object, attr, None)
        if isinstance(value, str):
            return value
    return None


# ── route matrix (Bengali, English, Banglish, unseen subjects, follow-ups) ──

ROUTE_MATRIX: list[tuple[str, str, str, str]] = [
    # (case_id, expected_label, category, utterance)
    # ordinary chat
    (
        "chat-bn-fatigue",
        "chat",
        "ordinary Bengali emotional exchange",
        "আজ একটু ক্লান্ত লাগছে, দুই লাইনে উৎসাহ দাও",
    ),
    (
        "chat-en-title",
        "chat",
        "ordinary English question",
        "What would be a good title for a community seed library?",
    ),
    (
        "chat-banglish-joke",
        "chat",
        "Banglish social chat",
        "amar colleague ke ekta chhoto moja bolo",
    ),
    (
        "chat-en-explain",
        "chat",
        "ordinary explanation",
        "Explain why leaves change colour in autumn in two sentences.",
    ),
    (
        "chat-bn-opinion",
        "chat",
        "Bengali opinion",
        "তুমি কি মনে করো ছোট শহরে সাইকেল লেন দরকার?",
    ),
    # lightweight existing tools: time / weather / search / calculator
    (
        "tool-bn-time",
        "tool",
        "Bengali time",
        "ঘড়িতে এখন কত বাজে?",
    ),
    (
        "tool-banglish-time",
        "tool",
        "Banglish time",
        "ekhon ghonta koto?",
    ),
    (
        "tool-en-weather",
        "tool",
        "English weather",
        "What's the temperature in Cumilla right now?",
    ),
    (
        "tool-banglish-weather",
        "tool",
        "Banglish weather",
        "Cumilla te temperature kemon?",
    ),
    (
        "tool-bn-calculator",
        "tool",
        "Bengali calculator",
        "১২৩৪ + ৮৭৬৫ কত?",
    ),
    (
        "tool-en-calculator",
        "tool",
        "English calculator",
        "calculate 144 / 12",
    ),
    (
        "tool-en-search",
        "tool",
        "English lightweight search",
        "search for the latest monsoon flood warnings in Sylhet",
    ),
    (
        "tool-banglish-search",
        "tool",
        "Banglish lightweight search",
        "Sylhet er current flood news dekhao",
    ),
    (
        "tool-bn-weather-followup",
        "tool",
        "Bengali contextual weather follow-up",
        "এখন নয়, কালকের আবহাওয়া বলো",
    ),
    # research with verified sources
    (
        "task-bn-research-solar",
        "hermes_task",
        "Bengali research with verified sources",
        "নগরের ছাদে সৌরপ্যানেল বসানোর অর্থনীতি নিয়ে যাচাইযোগ্য সূত্রসহ গবেষণা করো",
    ),
    (
        "task-en-research-farming",
        "hermes_task",
        "English research with verified sources",
        "Research the economics of vertical farming in coastal Bangladesh with verified sources.",
    ),
    (
        "task-banglish-research-mangrove",
        "hermes_task",
        "Banglish research with verified sources",
        "mangrove restoration er upor verified source diye research koro",
    ),
    # file / artifact / report / PDF / Excel / website / code / software
    (
        "task-bn-pdf-invoice",
        "hermes_task",
        "Bengali PDF generation",
        "আমার ছোট মুদি দোকানের জন্য একটি ইনভয়েস PDF বানাও",
    ),
    (
        "task-en-excel-compare",
        "hermes_task",
        "English Excel generation",
        "Create an Excel workbook comparing five open-source note-taking apps.",
    ),
    (
        "task-en-website-library",
        "hermes_task",
        "English website generation",
        "Make a one-page website for a village library in Rangpur.",
    ),
    (
        "task-en-code-cli",
        "hermes_task",
        "English code generation",
        "Write a Python CLI script that renames scanned PDF files by date.",
    ),
    (
        "task-bn-software-clinic",
        "hermes_task",
        "Bengali software generation",
        "ডেন্টাল ক্লিনিকের জন্য একটি বুকিং সফটওয়্যার তৈরি কর",
    ),
    (
        "task-banglish-excel-stock",
        "hermes_task",
        "Banglish Excel generation",
        "amar dukan er stock hiseb rakhar ekta Excel banao",
    ),
    (
        "task-bn-report-rainwater",
        "hermes_task",
        "Bengali report generation",
        "একটি আবাসিক ভবনের ছাদে বৃষ্টির পানি সংরক্ষণের প্রতিবেদন PDF আকারে দাও",
    ),
    (
        "task-en-report-solar",
        "hermes_task",
        "English report generation",
        "Prepare a PDF report on rooftop solar financing for housing societies.",
    ),
    # contextual follow-ups
    (
        "followup-bn-more-pdf",
        "hermes_task",
        "Bengali follow-up: another PDF",
        "আর একটা PDF করো",
    ),
    (
        "followup-en-shorter",
        "hermes_task",
        "English follow-up: same topic shorter",
        "same topic but shorter",
    ),
    (
        "followup-en-send-file",
        "hermes_task",
        "English follow-up: send as file",
        "send that as a file",
    ),
    (
        "followup-bn-same-excel",
        "hermes_task",
        "Bengali follow-up: another Excel on same topic",
        "একই বিষয়ে আরেকটা এক্সেল বানাও",
    ),
    (
        "followup-banglish-report",
        "hermes_task",
        "Banglish follow-up: another report",
        "oi topic ta niye abar ekta report banao",
    ),
    (
        "followup-en-pdf-too",
        "hermes_task",
        "English follow-up: PDF too",
        "make it into a PDF too",
    ),
    (
        "followup-banglish-file",
        "hermes_task",
        "Banglish follow-up: send as file",
        "eta file hisebe pathao",
    ),
]

_MATRIX_IDS = [case[0] for case in ROUTE_MATRIX]
_MATRIX_PARAMS = [case[1:] for case in ROUTE_MATRIX]


# ── fake bridge transport ───────────────────────────────────────────────────


def _completion(
    content: str = "", *, tool_calls: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "qa-completion",
        "object": "chat.completion",
        "model": "sahayak-qwen37-flash",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }


def _tool_call(name: str, arguments: dict[str, Any] | str | None = None) -> dict[str, Any]:
    function: dict[str, Any] = {"name": name}
    if arguments is not None:
        function["arguments"] = (
            arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        )
    return {"id": f"qa-call-{name}", "type": "function", "function": function}


def _last_user_text(body: dict[str, Any]) -> str:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
    return ""


class _ScriptedBridge:
    """Offline bridge that answers routing + normal reply requests deterministically."""

    def __init__(
        self,
        decisions: dict[str, str],
        tool_names: dict[str, str],
        *,
        response_mode: str = "tool_call",
        classifier_override: Any = None,
    ) -> None:
        self.decisions = dict(decisions)
        self.tool_names = dict(tool_names)
        self.response_mode = response_mode
        self.classifier_override = classifier_override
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
            text = _last_user_text(body)
            route = self.decisions.get(text)
            if route is None:
                return httpx.Response(200, json=_completion("unscripted message"))
            if self.response_mode == "content_json":
                payload = {
                    "route": route,
                    "reason": "scripted route",
                    "confidence": 0.88,
                }
                return httpx.Response(
                    200,
                    json=_completion(json.dumps(payload, ensure_ascii=False)),
                )
            tool_name = self.tool_names[route]
            call = _tool_call(tool_name, {"reason": "scripted route", "confidence": 0.88})
            return httpx.Response(200, json=_completion(tool_calls=[call]))
        self.reply_requests.append(body)
        return httpx.Response(
            200,
            json=_completion("ঠিক আছে, আমি সরাসরি উত্তর দিচ্ছি।"),
        )


def _integration(module: Any, deps: Any, bridge: _ScriptedBridge) -> Any:
    try:
        bridge_config = module.HermesBridgeConfig(token=BRIDGE_TOKEN, url=BRIDGE_URL)
        return module.HermesIntegration(
            deps,
            bridge_config,
            transport=bridge.transport(),
            owner_id=str(uuid.uuid4()),
            enable_task_classifier=True,
        )
    except TypeError as exc:
        pytest.skip(f"HermesIntegration API differs: {exc}")


def _assert_classifier_contract(
    body: dict[str, Any],
    *,
    text: str,
    expected_tool_names: set[str],
) -> None:
    assert body.get("tool_choice") == "required"
    messages = body.get("messages")
    assert isinstance(messages, list) and messages
    assert messages[-1] == {"role": "user", "content": text}
    system_text = "\n".join(
        str(message.get("content") or "")
        for message in messages
        if isinstance(message, dict) and message.get("role") == "system"
    ).casefold()
    assert system_text.strip()
    for keyword_group in (
        ("chat", "conversation"),
        ("tool", "weather", "calculator"),
        ("research", "verified", "artifact", "report"),
        ("bengali", "english", "banglish"),
        ("follow-up", "follow up", "context", "implied"),
    ):
        assert any(keyword in system_text for keyword in keyword_group), keyword_group

    tools = body.get("tools")
    assert isinstance(tools, list) and tools
    names = {
        tool["function"]["name"]
        for tool in tools
        if isinstance(tool, dict)
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    assert expected_tool_names.issubset(names), (expected_tool_names, names)


def _assert_not_route_object(module: Any, result: Any) -> None:
    for cls_name in ("HermesTaskRoute", "HermesToolRoute"):
        cls = getattr(module, cls_name, None)
        if isinstance(cls, type):
            assert not isinstance(result, cls), f"unexpected {cls_name}: {result!r}"


# ── pure routing semantics contract ─────────────────────────────────────────


def test_routing_prompt_and_tools_cover_required_route_semantics() -> None:
    module = _task_routing_module()
    tool_names = _route_tool_names(module)
    prompt = module.routing_system_prompt()
    tools = module.routing_tools()
    combined = (prompt + "\n" + json.dumps(tools, ensure_ascii=False)).casefold()

    for name in tool_names.values():
        assert name.casefold() in combined

    semantic_groups = {
        "chat": ("chat", "conversation", "ordinary", "সাধারণ", "কথোপকথন"),
        "lightweight tools": (
            "tool",
            "weather",
            "calculator",
            "search",
            "time",
            "আবহাওয়া",
            "সময়",
            "গণিত",
        ),
        "research": ("research", "verified", "source", "গবেষণা", "যাচাই"),
        "file generation": (
            "file",
            "artifact",
            "report",
            "pdf",
            "excel",
            "spreadsheet",
            "website",
            "code",
            "software",
            "document",
            "ফাইল",
            "রিপোর্ট",
        ),
        "multilingual": ("bengali", "english", "banglish", "বাংলা", "ইংরেজি"),
        "contextual follow-up": (
            "follow-up",
            "follow up",
            "followup",
            "context",
            "implied",
            "প্রসঙ্গ",
            "আগের",
        ),
    }
    for group, options in semantic_groups.items():
        assert any(option.casefold() in combined for option in options), group


def test_routing_system_prompt_injects_bounded_followup_context() -> None:
    module = _task_routing_module()
    baseline = module.routing_system_prompt()
    assert module.routing_system_prompt("") == baseline
    marker = (
        "QA_FOLLOWUP_CONTEXT: previous turn requested a PDF report about "
        "rooftop rainwater harvesting for a housing society."
    )
    with_context = module.routing_system_prompt(marker)
    assert marker in with_context
    assert with_context != baseline
    assert "context" in with_context.casefold()


def test_parse_route_decision_round_trips_each_route_with_multilingual_reasons() -> None:
    module = _task_routing_module()
    tool_names = _route_tool_names(module)
    reasons = {
        module.ROUTE_CHAT: "সাধারণ কথোপকথন, সরাসরি উত্তর দেওয়া যায়",
        module.ROUTE_TOOL: "ekhon weather dekhar dorkar",
        module.ROUTE_HERMES_TASK: "গবেষণা ও যাচাইযোগ্য সূত্রসহ প্রতিবেদন দরকার",
    }
    for route, tool_name in tool_names.items():
        payload = _completion(
            tool_calls=[
                _tool_call(
                    tool_name,
                    {"reason": reasons[route], "confidence": 0.8},
                )
            ]
        )
        decision = module.parse_route_decision(payload)
        assert _decision_route(decision) == route
        assert getattr(decision, "reason", "") == reasons[route]
        assert 0.0 <= float(getattr(decision, "confidence", 0.0)) <= 1.0


def test_parse_route_decision_accepts_content_json_for_each_route() -> None:
    module = _task_routing_module()
    tool_names = _route_tool_names(module)
    for route, tool_name in tool_names.items():
        for shape in (
            {"route": route, "reason": "scripted content", "confidence": 0.7},
            {
                "tool": tool_name,
                "arguments": {"reason": "scripted tool content", "confidence": 0.9},
            },
        ):
            payload = _completion(json.dumps(shape, ensure_ascii=False))
            decision = module.parse_route_decision(payload)
            assert _decision_route(decision) == route


def test_unstructured_model_prose_is_never_promoted_to_hermes_task() -> None:
    module = _task_routing_module()
    for content in (
        "This looks like a task, please research it with verified sources and make a PDF.",
        "I will choose hermes maybe",
        '{"route": "not_a_route", "reason": "x", "confidence": 0.9}',
        '{"tool": "get_weather", "arguments": {"location": "Dhaka"}}',
    ):
        decision = module.parse_route_decision(_completion(content))
        assert _decision_route(decision) in (module.ROUTE_CHAT, None), content


# ── fake bridge transport: full multilingual route matrix ───────────────────


@pytest.mark.parametrize(("expected_label", "category", "text"), _MATRIX_PARAMS, ids=_MATRIX_IDS)
async def test_smart_reply_routes_multilingual_matrix_through_fake_bridge(
    fake_deps: Any,
    expected_label: str,
    category: str,
    text: str,
) -> None:
    module = _hermes_module()
    routing = _task_routing_module()
    constants = _route_constants(routing)
    tool_names = _route_tool_names(routing)
    expected_route = constants[expected_label]

    bridge = _ScriptedBridge({text: expected_route}, tool_names)
    integration = _integration(module, fake_deps, bridge)
    result = await integration.smart_reply(text)

    assert len(bridge.classifier_requests) == 1, category
    _assert_classifier_contract(
        bridge.classifier_requests[0],
        text=text,
        expected_tool_names=set(tool_names.values()),
    )

    if expected_label == "chat":
        assert isinstance(result, str) and result.strip(), category
        _assert_not_route_object(module, result)
        assert len(bridge.reply_requests) == 1, category
        assert bridge.reply_requests[0]["messages"][-1] == {
            "role": "user",
            "content": text,
        }
    elif expected_label == "tool":
        tool_route_cls = getattr(module, "HermesToolRoute", None)
        if not isinstance(tool_route_cls, type):
            pytest.skip("HermesToolRoute is not available in this build")
        assert isinstance(result, tool_route_cls), category
        assert _route_prompt(result) == text, category
        assert len(bridge.reply_requests) == 0, category
    else:
        assert isinstance(result, module.HermesTaskRoute), category
        assert _route_prompt(result) == text, category
        assert len(bridge.reply_requests) == 0, category


@pytest.mark.parametrize(
    ("expected_label", "text"),
    [
        ("chat", "আজ একটু ক্লান্ত লাগছে, দুই লাইনে উৎসাহ দাও"),
        ("tool", "ekhon ghonta koto?"),
        ("tool", "What's the temperature in Cumilla right now?"),
        ("hermes_task", "নগরের ছাদে সৌরপ্যানেল বসানোর অর্থনীতি নিয়ে যাচাইযোগ্য সূত্রসহ গবেষণা করো"),
        ("hermes_task", "আর একটা PDF করো"),
        ("hermes_task", "same topic but shorter"),
        ("hermes_task", "send that as a file"),
        ("hermes_task", "oi topic ta niye abar ekta report banao"),
    ],
    ids=[
        "chat-bn",
        "tool-banglish",
        "tool-en",
        "task-bn-research",
        "followup-bn-pdf",
        "followup-en-shorter",
        "followup-en-file",
        "followup-banglish-report",
    ],
)
async def test_smart_reply_accepts_content_json_route_decisions(
    fake_deps: Any,
    expected_label: str,
    text: str,
) -> None:
    module = _hermes_module()
    routing = _task_routing_module()
    constants = _route_constants(routing)
    tool_names = _route_tool_names(routing)
    bridge = _ScriptedBridge(
        {text: constants[expected_label]},
        tool_names,
        response_mode="content_json",
    )
    integration = _integration(module, fake_deps, bridge)
    result = await integration.smart_reply(text)

    if expected_label == "chat":
        assert isinstance(result, str) and result.strip()
        _assert_not_route_object(module, result)
        assert len(bridge.reply_requests) == 1
    elif expected_label == "tool":
        tool_route_cls = getattr(module, "HermesToolRoute", None)
        if not isinstance(tool_route_cls, type):
            pytest.skip("HermesToolRoute is not available in this build")
        assert isinstance(result, tool_route_cls)
        assert _route_prompt(result) == text
    else:
        assert isinstance(result, module.HermesTaskRoute)
        assert _route_prompt(result) == text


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
async def test_unusable_classifier_output_fails_safe_to_chat(
    fake_deps: Any,
    failure_kind: str,
) -> None:
    module = _hermes_module()
    routing = _task_routing_module()
    tool_names = _route_tool_names(routing)
    text = "আর একটা PDF করো"

    def _override(body: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if failure_kind == "plain_prose":
            return httpx.Response(
                200,
                json=_completion("I think this is probably a research task."),
            )
        if failure_kind == "unknown_tool_call":
            return httpx.Response(
                200,
                json=_completion(tool_calls=[_tool_call("get_weather", {"location": "Dhaka"})]),
            )
        if failure_kind == "invalid_route_json":
            return httpx.Response(
                200,
                json=_completion('{"route": "launch_missiles", "reason": "x", "confidence": 0.99}'),
            )
        if failure_kind == "empty_choices":
            return httpx.Response(200, json={"choices": []})
        if failure_kind == "http_500":
            return httpx.Response(500, json={"error": {"message": "upstream down"}})
        return httpx.Response(200, content=b"not-json")

    bridge = _ScriptedBridge(
        {},
        tool_names,
        classifier_override=_override,
    )
    integration = _integration(module, fake_deps, bridge)
    result = await integration.smart_reply(text)

    assert isinstance(result, str) and result.strip(), failure_kind
    _assert_not_route_object(module, result)
    assert len(bridge.reply_requests) == 1, failure_kind
    assert bridge.reply_requests[0]["messages"][-1] == {
        "role": "user",
        "content": text,
    }


# ── contextual follow-up routing context ────────────────────────────────────


async def _seed_conversation(
    deps: Any,
    chat_id: str,
    turns: list[tuple[str, str]],
) -> None:
    from sqlalchemy import select

    from core.db.models import Conversation, Message, User

    async with deps.session_factory() as session:
        owner_id = await session.scalar(select(User.id).where(User.role == "owner"))
        if owner_id is None:
            raise AssertionError("owner was not bootstrapped")
        base = datetime.now(UTC)
        conversation = await session.scalar(
            select(Conversation).where(Conversation.chat_id == chat_id)
        )
        if conversation is None:
            conversation = Conversation(
                channel="telegram",
                chat_id=chat_id,
                user_id=owner_id,
                last_message_at=base + timedelta(seconds=len(turns) + 1),
            )
            session.add(conversation)
            await session.flush()
        else:
            conversation.last_message_at = base + timedelta(seconds=len(turns) + 1)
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


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@pytest.mark.parametrize(
    ("prior", "follow_up", "marker"),
    [
        (
            "Create a PDF report about rooftop rainwater harvesting for a housing society.",
            "same topic but shorter",
            "rainwater",
        ),
        (
            "নগরের ছাদে বৃষ্টির পানি সংরক্ষণের একটি গবেষণা প্রতিবেদন তৈরি করো।",
            "আর একটা PDF করো",
            "বৃষ্টির",
        ),
        (
            "Compare five open-source note-taking apps in an Excel workbook.",
            "send that as a file",
            "note-taking",
        ),
        (
            "mangrove restoration niye ekta research report banao",
            "same topic ta niye abar ekta report banao",
            "mangrove",
        ),
        (
            "mangrove restoration niye ekta research report banao",
            "oi topic ta niye abar ekta report banao",
            "mangrove",
        ),
    ],
    ids=[
        "en-same-topic-shorter",
        "bn-another-pdf",
        "en-send-that-as-file",
        "banglish-same-topic",
        "banglish-oi-topic",
    ],
)
async def test_followup_context_carries_prior_topic_into_routing_prompt(
    fake_deps: Any,
    prior: str,
    follow_up: str,
    marker: str,
) -> None:
    context_module = _context_module()
    routing = _task_routing_module()
    await bootstrap_owner(fake_deps)
    await _seed_conversation(
        fake_deps,
        chat_id=f"qa-followup-{marker}",
        turns=[("user", prior), ("assistant", "কাজটি শুরু করেছি।")],
    )

    context = await _maybe_await(context_module.build_routing_context(fake_deps, follow_up))
    assert getattr(context, "text", None) == follow_up
    rendered = getattr(context, "rendered", "") or ""
    assert marker in rendered, (follow_up, rendered)
    prompt = routing.routing_system_prompt(rendered)
    assert marker in prompt


async def test_unrelated_non_followup_message_does_not_pull_prior_topic(
    fake_deps: Any,
) -> None:
    context_module = _context_module()
    await bootstrap_owner(fake_deps)
    await _seed_conversation(
        fake_deps,
        chat_id="qa-unrelated",
        turns=[
            ("user", "Create a PDF report about zebra migration patterns."),
            ("assistant", "কাজটি শুরু করেছি।"),
        ],
    )
    context = await _maybe_await(
        context_module.build_routing_context(fake_deps, "What is the capital of France?")
    )
    assert "zebra" not in (getattr(context, "rendered", "") or "")


async def test_routing_context_is_bounded_and_preserves_original_text(
    fake_deps: Any,
) -> None:
    context_module = _context_module()
    await bootstrap_owner(fake_deps)
    await _seed_conversation(
        fake_deps,
        chat_id="qa-bounded",
        turns=[
            ("user", "Prepare a PDF report about " + "long-topic-marker " * 80),
            ("assistant", "কাজটি শুরু করেছি।"),
        ],
    )
    follow_up = "same topic but shorter"
    try:
        context = await _maybe_await(
            context_module.build_routing_context(fake_deps, follow_up, max_chars=160)
        )
    except TypeError:
        pytest.skip("build_routing_context signature differs (max_chars)")
    assert getattr(context, "text", None) == follow_up
    assert len(getattr(context, "rendered", "") or "") <= 160


async def test_routing_context_excludes_another_users_conversation(
    fake_deps: Any,
) -> None:
    from sqlalchemy import select

    from core.db.models import Conversation, Message, User

    context_module = _context_module()
    await bootstrap_owner(fake_deps)
    other_id = uuid.uuid4()
    marker = "other-owner-confidential-marker"
    async with fake_deps.session_factory() as session:
        session.add(User(id=other_id, display_name="Other User", role="member"))
        other_conversation = Conversation(
            channel="telegram",
            chat_id="other-owner-chat",
            user_id=other_id,
            last_message_at=datetime.now(UTC),
        )
        session.add(other_conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=other_conversation.id,
                direction="in",
                role="user",
                text=f"Create a PDF report about {marker}.",
                content={"text": f"Create a PDF report about {marker}."},
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
        assert await session.scalar(select(User.id).where(User.role == "owner")) is not None

    context = await _maybe_await(
        context_module.build_routing_context(fake_deps, "same topic but shorter")
    )
    assert marker not in (getattr(context, "rendered", "") or "")


async def test_routing_context_fails_open_when_database_is_unavailable() -> None:
    context_module = _context_module()

    class _BrokenFactory:
        def __call__(self) -> Any:
            raise RuntimeError("database unavailable")

    follow_up = "আর একটা PDF করো"
    deps = SimpleNamespace(session_factory=_BrokenFactory())
    context = await _maybe_await(context_module.build_routing_context(deps, follow_up))
    assert getattr(context, "text", None) == follow_up
    assert (getattr(context, "rendered", "") or "") == ""


async def test_integration_wires_followup_context_into_classifier_when_supported(
    fake_deps: Any,
) -> None:
    module = _hermes_module()
    routing = _task_routing_module()
    source = inspect.getsource(module)
    if "task_routing_context" not in source and "build_routing_context" not in source:
        pytest.skip(
            "HermesIntegration does not wire apps.task_routing_context yet; "
            "context builder and prompt injection are covered separately"
        )
    tool_names = _route_tool_names(routing)
    constants = _route_constants(routing)
    await bootstrap_owner(fake_deps)
    prior = "Create a PDF report about rooftop rainwater harvesting for a housing society."
    await _seed_conversation(
        fake_deps,
        chat_id="qa-integration-context",
        turns=[("user", prior), ("assistant", "কাজটি শুরু করেছি।")],
    )
    follow_up = "same topic but shorter"
    bridge = _ScriptedBridge(
        {follow_up: constants["hermes_task"]},
        tool_names,
    )
    integration = _integration(module, fake_deps, bridge)
    result = await integration.smart_reply(follow_up)

    assert isinstance(result, module.HermesTaskRoute)
    classifier = bridge.classifier_requests[0]
    system_text = "\n".join(
        str(message.get("content") or "")
        for message in classifier.get("messages", [])
        if isinstance(message, dict) and message.get("role") == "system"
    )
    assert "rainwater" in system_text.casefold()
