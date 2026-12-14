"""Certification: the MCP adapter's policy-denial contract on BOTH flip paths.

Finding under test
    A scratch test reported that a *post-build* policy flip made the MCP handler
    return the Bengali string from :func:`core.tools.base.run_sandboxed` instead
    of the structured JSON denial, while a build-time disable returned the
    structured denial.

Verdict (this file pins it)
    * Canonical flip (``monkeypatch.setattr(core.tools.policy, "is_tool_enabled",
      ...)``) — the structured denial is returned; the scratch observation did
      not reproduce.
    * Module-object swap (``sys.modules["core.tools.policy"]`` replaced while the
      ``core.tools.policy`` package attribute stayed stale) — this DID leak the
      Bengali string: ``import core.tools.policy as m`` resolves the stale
      package attribute, while ``run_sandboxed``'s ``from ... import`` resolves
      ``sys.modules``. ``core/tools/mcp_server.py`` ``policy_check_indirect`` now
      resolves through ``importlib.import_module`` (``sys.modules`` first), so
      both layers agree and BOTH paths return the structured denial.

    Non-execution is proven on every path by replacing the registered tool's
    ``run`` with a sentinel via :func:`dataclasses.replace`: a denied call must
    leave the sentinel uncalled (no tool body, and no ``run_sandboxed`` body).

Hermetic: no ``mcp`` SDK, no network, no model.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

import core.tools.mcp_server as mcp_server
import core.tools.policy as policy
from core.tools.base import Tool, run_sandboxed
from core.tools.builtin import build_default_tools
from core.tools.registry import ToolRegistry

TARGET = "calculator"
# A policy-denied name that is NOT in ``_ENABLED_TOOLS`` (build-time disable).
NEVER_ENABLED = "observe_logs"
# Any Bengali denial text from run_sandboxed is a contract violation here.
BENGALI_DENIAL_MARKER = "নিরাপত্তা"


def _registry_with_sentinel(executed: list[dict[str, Any]]) -> tuple[ToolRegistry, Tool]:
    """Register the builtins but swap TARGET's body for an execution sentinel."""

    async def sentinel(**kwargs: Any) -> str:
        executed.append(kwargs)
        return "EXECUTED"

    tools = [
        replace(tool, run=sentinel) if tool.name == TARGET else tool
        for tool in build_default_tools()
    ]
    registry = ToolRegistry(tools)
    tool = registry.get(TARGET)
    assert tool is not None, f"builtin {TARGET!r} must exist"
    assert tool.run is sentinel, "sentinel must be the registered body"
    return registry, tool


def _assert_structured_denial(payload: str, tool: str = TARGET) -> dict[str, Any]:
    """The exact denial contract: parseable JSON, status=denied, no Bengali text."""
    assert BENGALI_DENIAL_MARKER not in payload, (
        f"contract violation: run_sandboxed's Bengali denial leaked to the MCP "
        f"client instead of the structured denial: {payload!r}"
    )
    data: dict[str, Any] = json.loads(payload)  # must parse — never a free-form string
    assert data["status"] == "denied"
    assert data["tool"] == tool
    assert "deny-by-default" in data["message"]
    assert data["reason"] == "disabled by policy"
    return data


def _policy_disabled_tool() -> Tool:
    """An enabled tool whose NAME the policy denies (build-time disable)."""

    async def sentinel(**kwargs: Any) -> str:  # pragma: no cover - guard
        raise AssertionError("denied tool body must never run")

    return Tool(
        name=NEVER_ENABLED,
        description="not permitted by policy",
        parameters={"type": "object", "properties": {}},
        run=sentinel,
        enabled=True,
    )


# ── path 1: build-time policy disable ───────────────────────────────────────


def test_build_time_disable_is_not_advertised() -> None:
    """A policy-denied tool is absent from the exposure set at build time."""
    assert policy.is_tool_enabled(NEVER_ENABLED) is False

    tool = _policy_disabled_tool()
    registry = ToolRegistry([*build_default_tools(), tool])

    exposed = {t.name for t in mcp_server.select_exposed_tools(registry)}
    assert NEVER_ENABLED not in exposed
    assert TARGET in exposed


async def test_build_time_disable_returns_structured_denial() -> None:
    """Even a handler created for a denied tool refuses with the structured payload."""
    tool = _policy_disabled_tool()
    executed: list[dict[str, Any]] = []

    async def sentinel(**kwargs: Any) -> str:
        executed.append(kwargs)  # pragma: no cover - guard
        return "EXECUTED"

    registry = ToolRegistry([*build_default_tools(), replace(tool, run=sentinel)])
    denied_tool = registry.get(NEVER_ENABLED)
    assert denied_tool is not None
    handler = mcp_server.make_tool_handler(denied_tool, registry=registry)
    payload = await handler()

    _assert_structured_denial(payload, NEVER_ENABLED)
    assert executed == [], "denied tool body must not execute"


# ── path 2: post-build flip via the canonical attribute patch ───────────────


async def test_allowed_tool_executes_before_flip() -> None:
    """Control: the same handler DOES execute the sentinel while policy allows it."""
    executed: list[dict[str, Any]] = []
    registry, tool = _registry_with_sentinel(executed)
    handler = mcp_server.make_tool_handler(tool, registry=registry)

    result = await handler(expression="1+1")

    assert result == "EXECUTED"
    assert executed == [{"expression": "1+1"}]


async def test_post_build_flip_attribute_patch_returns_structured_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`monkeypatch.setattr(core.tools.policy, ...)` is seen by the handler."""
    executed: list[dict[str, Any]] = []
    registry, tool = _registry_with_sentinel(executed)
    handler = mcp_server.make_tool_handler(tool, registry=registry)
    assert await handler(expression="1+1") == "EXECUTED"
    executed.clear()

    original = policy.is_tool_enabled
    monkeypatch.setattr(
        policy,
        "is_tool_enabled",
        lambda name: False if name == TARGET else original(name),
    )

    payload = await handler(expression="2+2")

    _assert_structured_denial(payload)
    assert executed == [], "flipped tool body must not execute"


# ── path 3: post-build flip via module-object replacement ───────────────────


def _fake_policy_module(original: Callable[[str], bool]) -> types.ModuleType:
    """A policy module object that denies TARGET (all else delegates)."""
    module = types.ModuleType("core.tools.policy")
    # __dict__ keeps both ruff (no constant setattr) and mypy (ModuleType has no
    # statically declared attributes) happy.
    module.__dict__.update(
        {
            "is_tool_enabled": lambda name: False if name == TARGET else original(name),
            "enabled_tools": policy.enabled_tools,
        }
    )
    return module


def test_policy_check_indirect_sees_module_object_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call-time re-check must resolve the policy the same way run_sandboxed does."""
    monkeypatch.setitem(
        sys.modules, "core.tools.policy", _fake_policy_module(policy.is_tool_enabled)
    )

    assert mcp_server.policy_check_indirect(TARGET) is False
    assert mcp_server.policy_check_indirect("get_weather") is True


async def test_post_build_flip_module_swap_returns_structured_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: a sys.modules swap alone must NOT leak run_sandboxed's Bengali text."""
    executed: list[dict[str, Any]] = []
    registry, tool = _registry_with_sentinel(executed)
    handler = mcp_server.make_tool_handler(tool, registry=registry)

    # Depends on sys.modules only; the ``core.tools.policy`` package attribute
    # intentionally keeps the original (stale) module — the exact asymmetry that
    # produced the leaked string.
    monkeypatch.setitem(
        sys.modules, "core.tools.policy", _fake_policy_module(policy.is_tool_enabled)
    )

    payload = await handler(expression="3+3")

    _assert_structured_denial(payload)
    assert executed == [], "flipped tool body must not execute"


# ── the shared choke point stays authoritative ──────────────────────────────


async def test_run_sandboxed_still_denies_under_module_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """policy.py authority is preserved: direct execution paths still deny."""
    monkeypatch.setitem(
        sys.modules, "core.tools.policy", _fake_policy_module(policy.is_tool_enabled)
    )

    executed: list[dict[str, Any]] = []
    _registry, tool = _registry_with_sentinel(executed)

    result = await run_sandboxed(tool)

    assert result != "EXECUTED"
    assert BENGALI_DENIAL_MARKER in result  # run_sandboxed keeps its own contract
    assert executed == []


async def test_policy_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the policy check itself raises, the handler denies and executes nothing."""

    async def sentinel(**kwargs: Any) -> str:  # pragma: no cover - guard
        raise AssertionError("body must not run when the policy check errors")

    tool = Tool(
        name=TARGET,
        description="d",
        parameters={"type": "object", "properties": {"expression": {"type": "string"}}},
        run=sentinel,
    )
    handler = mcp_server.make_tool_handler(tool)

    def boom(name: str) -> bool:
        raise RuntimeError("policy backend unavailable")

    monkeypatch.setattr(mcp_server, "is_tool_enabled", boom)

    payload = await handler(expression="1+1")

    assert json.loads(payload)["status"] == "denied"
