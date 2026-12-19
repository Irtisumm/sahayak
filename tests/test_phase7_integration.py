"""Focused offline tests for the Phase 7A integration adapter."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import apps.phase7_integration as phase7_integration
from apps import task_records
from apps.browser_contract import (
    BROWSER_DRIVER_AVAILABLE,
    ApprovalRequired,
    BrowserAction,
    BrowserRequest,
)
from apps.phase7_integration import (
    DEFAULT_CONTEXT_CHARS,
    ROUTE_CHAT,
    ROUTE_CODING,
    ROUTE_CONTROL,
    ROUTE_HERMES_TASK,
    ROUTE_RESEARCH,
    ROUTE_TOOL,
    BrowserDriverUnavailable,
    CapabilityAvailability,
    HandlerRequest,
    HandlerResult,
    Phase7Integration,
    SemanticRequest,
    build_context_block,
    load_coding_handler,
    load_research_handler,
    map_route,
)
from apps.task_routing import TaskRouteDecision


def _decision(route: str) -> TaskRouteDecision:
    return TaskRouteDecision(route=route, reason="test decision", confidence=0.9)


async def _recording_handler(
    calls: list[HandlerRequest],
    request: HandlerRequest,
) -> HandlerResult:
    calls.append(request)
    return HandlerResult(status="succeeded", route=request.route, summary="ok")


# ---------------------------------------------------------------------------
# route mapping
# ---------------------------------------------------------------------------


def test_existing_chat_tool_and_hermes_decisions_are_preserved() -> None:
    assert map_route(SemanticRequest(text="hi", decision=_decision(ROUTE_CHAT))).route == ROUTE_CHAT
    assert map_route(SemanticRequest(text="time", decision=_decision(ROUTE_TOOL))).route == ROUTE_TOOL
    route = map_route(SemanticRequest(text="build report", decision=_decision(ROUTE_HERMES_TASK)))
    assert route.route == ROUTE_HERMES_TASK
    assert route.degraded is False


def test_semantic_intent_refines_hermes_task_when_handlers_available() -> None:
    adapter = Phase7Integration(
        research_handler=lambda request: None,
        coding_handler=lambda request: None,
    )

    research = adapter.map_route(
        SemanticRequest(
            text="research the market",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="research",
        )
    )
    assert research.route == ROUTE_RESEARCH
    assert research.degraded is False
    assert research.handler_available is True

    coding = adapter.map_route(
        SemanticRequest(
            text="build a website",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="coding",
        )
    )
    assert coding.route == ROUTE_CODING
    assert coding.degraded is False
    assert coding.handler_available is True

    control = adapter.map_route(
        SemanticRequest(text="cancel task", decision=_decision(ROUTE_CHAT), intent="control")
    )
    assert control.route == ROUTE_CONTROL
    assert control.degraded is False


def test_capability_availability_falls_back_to_existing_route() -> None:
    adapter = Phase7Integration()
    research = adapter.map_route(
        SemanticRequest(
            text="research the market",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="research",
        )
    )
    assert research.route == ROUTE_HERMES_TASK
    assert research.degraded is True
    assert research.handler_available is False

    coding = adapter.map_route(
        SemanticRequest(
            text="build a website",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="coding",
        )
    )
    assert coding.route == ROUTE_HERMES_TASK
    assert coding.degraded is True

    disabled_control = map_route(
        SemanticRequest(text="pause", decision=_decision(ROUTE_CHAT), intent="control"),
        availability=CapabilityAvailability(control=False),
    )
    assert disabled_control.route == ROUTE_CHAT
    assert disabled_control.degraded is True


def test_extended_route_decision_and_availability_override() -> None:
    availability = CapabilityAvailability(research=True, coding=False)
    decision = {"route": "research", "reason": "explicit"}

    route = map_route(
        SemanticRequest(text="find sources", decision=decision),
        availability=availability,
    )
    assert route.route == ROUTE_RESEARCH
    assert route.degraded is False

    coding = map_route(
        SemanticRequest(text="edit project", decision=decision, intent="coding"),
        availability=availability,
    )
    assert coding.route == ROUTE_HERMES_TASK
    assert coding.degraded is True


# ---------------------------------------------------------------------------
# disabled fallback
# ---------------------------------------------------------------------------


def test_disabled_preserves_existing_chat_and_tool_decisions() -> None:
    adapter = Phase7Integration(enabled=False, research_handler=lambda request: None)
    chat = adapter.map_route(SemanticRequest(text="hello", decision=_decision(ROUTE_CHAT)))
    assert chat.route == ROUTE_CHAT
    assert chat.enabled is False
    assert chat.degraded is False

    tool = adapter.map_route(
        SemanticRequest(text="weather", decision=_decision(ROUTE_TOOL), intent="coding")
    )
    assert tool.route == ROUTE_TOOL
    assert tool.enabled is False
    assert tool.degraded is True


async def test_disabled_does_not_call_wired_handlers() -> None:
    calls: list[HandlerRequest] = []

    async def handler(request: HandlerRequest) -> HandlerResult:
        return await _recording_handler(calls, request)

    adapter = Phase7Integration(
        enabled=False,
        research_handler=handler,
        coding_handler=handler,
    )
    result = await adapter.execute(
        SemanticRequest(
            text="research this",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="research",
        )
    )
    assert result.status == "delegated"
    assert result.route == ROUTE_HERMES_TASK
    assert calls == []


async def test_chat_and_tool_delegate_without_handlers() -> None:
    adapter = Phase7Integration()
    chat_result = await adapter.execute(
        SemanticRequest(text="hello", decision=_decision(ROUTE_CHAT))
    )
    tool_result = await adapter.execute(
        SemanticRequest(text="time now", decision=_decision(ROUTE_TOOL))
    )
    assert chat_result.status == "delegated"
    assert chat_result.route == ROUTE_CHAT
    assert tool_result.status == "delegated"
    assert tool_result.route == ROUTE_TOOL


# ---------------------------------------------------------------------------
# no false browser claim
# ---------------------------------------------------------------------------


def test_browser_is_truthfully_unavailable() -> None:
    assert BROWSER_DRIVER_AVAILABLE is False
    adapter = Phase7Integration()
    assert adapter.browser_driver_available is False
    assert adapter.capability_available("browser_automation") is False

    route = adapter.map_route(
        SemanticRequest(
            text="open the site and submit the form",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="browser",
        )
    )
    assert route.route in {
        ROUTE_CHAT,
        ROUTE_TOOL,
        ROUTE_HERMES_TASK,
        ROUTE_RESEARCH,
        ROUTE_CODING,
        ROUTE_CONTROL,
    }
    assert route.route != "browser"
    assert route.browser_available is False
    assert "unavailable" in route.reason.casefold()


async def test_browser_actions_refused_without_driver() -> None:
    adapter = Phase7Integration()
    navigate = BrowserRequest(action=BrowserAction.NAVIGATE, url="https://example.com/")
    with pytest.raises(BrowserDriverUnavailable) as excinfo:
        await adapter.run_browser_action(navigate)
    assert "driver" in str(excinfo.value).casefold()

    with pytest.raises(BrowserDriverUnavailable):
        await adapter.execute(
            SemanticRequest(
                text="click the button",
                decision=_decision(ROUTE_HERMES_TASK),
                intent="browser",
            )
        )


# ---------------------------------------------------------------------------
# approval refusal
# ---------------------------------------------------------------------------


async def test_browser_submit_refused_without_approval_and_driver_not_called() -> None:
    calls: list[BrowserRequest] = []

    async def driver(request: BrowserRequest) -> dict[str, object]:
        calls.append(request)
        return {"ok": True}

    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com"},
    )

    with pytest.raises(ApprovalRequired):
        await Phase7Integration(browser_driver=driver).run_browser_action(request)
    assert calls == []

    with pytest.raises(ApprovalRequired):
        await Phase7Integration().run_browser_action(request)

    with pytest.raises(BrowserDriverUnavailable):
        await Phase7Integration().run_browser_action(request, approved=True)


async def test_approved_browser_submit_uses_driver() -> None:
    calls: list[BrowserRequest] = []

    async def driver(request: BrowserRequest) -> dict[str, object]:
        calls.append(request)
        return {"ok": True}

    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com"},
    )
    result = await Phase7Integration(browser_driver=driver).run_browser_action(
        request, approved="approval-123"
    )
    assert result["executed"] is True
    assert result["approval_id"] == "approval-123"
    assert len(calls) == 1


async def test_external_effects_refused_without_approval() -> None:
    calls: list[HandlerRequest] = []

    async def handler(request: HandlerRequest) -> HandlerResult:
        return await _recording_handler(calls, request)

    adapter = Phase7Integration(coding_handler=handler)
    with pytest.raises(ApprovalRequired):
        await adapter.execute(
            SemanticRequest(
                text="deploy the site",
                decision=_decision(ROUTE_HERMES_TASK),
                intent="coding",
                project_id="site",
                external_effect=True,
            )
        )
    assert calls == []

    with pytest.raises(ApprovalRequired):
        adapter.authorize_external_effect("deploy", destination="production")
    assert adapter.authorize_external_effect("deploy", approval_id="appr-9") == "appr-9"
    assert adapter.authorize_external_effect("deploy", approved=True) == "owner-approved"

    result = await adapter.execute(
        SemanticRequest(
            text="deploy the site",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="coding",
            project_id="site",
            external_effect=True,
            approval_id="appr-9",
        )
    )
    assert result.status == "succeeded"
    assert len(calls) == 1
    assert calls[0].approval_id == "appr-9"


# ---------------------------------------------------------------------------
# bounded context
# ---------------------------------------------------------------------------


async def test_context_block_includes_task_project_and_truthful_capabilities(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-ctx", "12345", "research topic")
    await task_records.append_progress(fake_deps, "task-ctx", "checked two sources")

    block = await build_context_block(
        fake_deps,
        "tell me about the research",
        project_id="demo-project",
        task_id="task-ctx",
        chat_id="12345",
        max_chars=700,
    )
    assert len(block.rendered) <= 700
    assert "project_id: demo-project" in block.rendered
    assert "task_id: task-ctx" in block.rendered
    assert "task_status: running" in block.rendered
    assert "task_progress: checked two sources" in block.rendered
    assert block.task_status == "running"
    assert block.task_partial is False
    assert block.browser_available is False

    lines = block.rendered.splitlines()
    available_line = next(line for line in lines if line.startswith("available:"))
    unavailable_line = next(line for line in lines if line.startswith("unavailable:"))
    assert "browser_automation" not in available_line
    assert "browser_automation" in unavailable_line
    assert "external_account_creation" in unavailable_line
    assert "unapproved_deployment" in unavailable_line


async def test_context_block_is_hard_bounded() -> None:
    tiny = await build_context_block(None, "hello", project_id="p", max_chars=120)
    assert len(tiny.rendered) <= 120
    assert tiny.truncated is True

    block = await build_context_block(
        None,
        "hello",
        project_id="demo-project",
        task_id="task-x",
        max_chars=500,
        browser_available=False,
    )
    assert len(block.rendered) <= 500
    assert "project_id: demo-project" in block.rendered
    assert "task_id: task-x" in block.rendered
    assert "browser_automation" in block.rendered


async def test_context_block_does_not_expose_another_owners_task(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-private", "12345", "private goal")
    await task_records.append_progress(fake_deps, "task-private", "secret progress")

    block = await build_context_block(
        fake_deps,
        "status please",
        task_id="task-private",
        chat_id="99999",
        max_chars=800,
    )
    assert block.task_status == "not_found"
    assert "secret progress" not in block.rendered
    assert "running" not in block.rendered


# ---------------------------------------------------------------------------
# handler protocols and lazy loading
# ---------------------------------------------------------------------------


def test_pipelines_are_not_imported_at_module_load() -> None:
    source = Path(phase7_integration.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            rendered = ast.unparse(node)
            assert "research_pipeline" not in rendered
            assert "coding_pipeline" not in rendered

    # Lazy loaders tolerate unconfigured pipelines without raising.
    assert load_research_handler() is None
    assert load_coding_handler() is None


async def test_wired_research_handler_receives_bounded_context(fake_deps) -> None:
    calls: list[HandlerRequest] = []

    async def research_handler(request: HandlerRequest) -> HandlerResult:
        return await _recording_handler(calls, request)

    adapter = Phase7Integration(deps=fake_deps, research_handler=research_handler)
    result = await adapter.execute(
        SemanticRequest(
            text="research topic",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="research",
            project_id="proj-1",
            task_id="task-r",
            chat_id="12345",
        )
    )
    assert result.status == "succeeded"
    assert result.route == ROUTE_RESEARCH
    assert len(calls) == 1
    assert calls[0].route == ROUTE_RESEARCH
    assert calls[0].project_id == "proj-1"
    assert "project_id: proj-1" in calls[0].context
    assert len(calls[0].context) <= DEFAULT_CONTEXT_CHARS


async def test_wired_coding_handler_accepts_mapping_result() -> None:
    calls: list[HandlerRequest] = []

    async def coding_handler(request: HandlerRequest) -> dict[str, object]:
        calls.append(request)
        return {"status": "succeeded", "summary": "built site"}

    adapter = Phase7Integration(coding_handler=coding_handler)
    result = await adapter.execute(
        SemanticRequest(
            text="build a site",
            decision=_decision(ROUTE_HERMES_TASK),
            intent="coding",
            project_id="site-project",
        )
    )
    assert result.status == "succeeded"
    assert result.route == ROUTE_CODING
    assert result.summary == "built site"
    assert calls[0].project_id == "site-project"
    assert calls[0].route == ROUTE_CODING
