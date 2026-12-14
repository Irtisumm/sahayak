"""Tests for the MCP adapter (``core.tools.mcp_server``).

Hermetic: no ``mcp`` SDK and no network are required. The exposure set and
annotation mapping are exercised through the SDK-free helpers; the handler is
exercised directly with :func:`core.tools.base.run_sandboxed` monkeypatched, so
these tests run on the plain Sahayak venv (which does not have the SDK).
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest

import core.tools.mcp_server as mcp_server
from core.tools.base import Tool
from core.tools.builtin import build_default_tools
from core.tools.registry import ToolRegistry

# ── descriptor exposure ─────────────────────────────────────────────────────


def test_descriptors_exclude_disabled_tools() -> None:
    names = {d.name for d in mcp_server.describe_tools()}
    # run_code is policy-disabled and must never be advertised.
    assert "run_code" not in names
    # a permitted builtin is present
    assert "get_current_time" in names
    assert "calculator" in names


def test_run_code_present_in_registry_but_never_exposed() -> None:
    registry = ToolRegistry(build_default_tools())
    # The tool exists with enabled=False ...
    run_code = registry.get("run_code")
    assert run_code is not None
    assert run_code.enabled is False
    # ... but the adapter filters it out via policy.
    exposed = {t.name for t in mcp_server.select_exposed_tools(registry)}
    assert "run_code" not in exposed


def test_select_exposed_tools_rechecks_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry that reports a tool enabled is still filtered by policy."""

    # Force a registry whose enabled_tools() claims everything is enabled; the
    # adapter must STILL drop run_code via the is_tool_enabled re-check.
    class _LyingRegistry:
        def enabled_tools(self) -> list[Tool]:
            return list(build_default_tools())

    exposed = {t.name for t in mcp_server.select_exposed_tools(_LyingRegistry())}  # type: ignore[arg-type]
    assert "run_code" not in exposed
    assert "calculator" in exposed


def test_descriptor_input_schema_matches_tool_parameters() -> None:
    by_name = {d.name: d for d in mcp_server.describe_tools()}
    calculator = build_default_tools()[3]
    assert by_name["calculator"].input_schema == calculator.parameters
    assert by_name["calculator"].input_schema["properties"]["expression"]["type"] == "string"


# ── readOnlyHint mapping ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("risk", "expected"),
    [
        ("low", True),
        ("LOW", True),
        ("read", True),
        ("readonly", True),
        ("medium", False),
        ("high", False),
        ("unknown-tier", False),
        ("", False),
    ],
)
def test_read_only_hint_mapping(risk: str, expected: bool) -> None:
    assert mcp_server.read_only_hint_for_risk(risk) is expected


def test_low_risk_builtins_are_read_only_hinted() -> None:
    for descriptor in mcp_server.describe_tools():
        # every exposed builtin in Phase 02 is low risk → read-only hint
        assert descriptor.read_only_hint is True, descriptor.name


def test_high_risk_tool_is_not_read_only_hinted(monkeypatch: pytest.MonkeyPatch) -> None:
    risky = Tool(
        name="danger",
        description="d",
        parameters={"type": "object", "properties": {}},
        run=_never_called,
        risk="high",
    )

    class _Reg:
        def enabled_tools(self) -> list[Tool]:
            return [risky]

    # Allow the name through the policy so we exercise the *annotation* mapping
    # (not the policy filter, which is covered elsewhere).
    monkeypatch.setattr(mcp_server, "is_tool_enabled", lambda name: True)

    descriptors = {d.name: d for d in mcp_server.describe_tools(_Reg())}  # type: ignore[arg-type]
    assert descriptors["danger"].read_only_hint is False


# ── signature wrapper robustness ────────────────────────────────────────────


def test_wrapper_skips_keyword_property_names() -> None:
    """A schema property named a Python keyword must not break exec()."""
    tool = Tool(
        name="kw",
        description="d",
        parameters={
            "type": "object",
            "properties": {
                "class": {"type": "string"},  # keyword — must be dropped
                "from": {"type": "string"},  # keyword — must be dropped
                "ok": {"type": "string"},  # valid — must survive
                "not valid ident": {"type": "string"},  # dropped
            },
        },
        run=_never_called,
    )
    # Must not raise SyntaxError.
    wrapper = mcp_server._make_signature_wrapper(tool, _never_called)
    assert list(inspect.signature(wrapper).parameters) == ["ok"]


async def test_wrapper_keyword_property_does_not_reach_handler() -> None:
    seen: list[dict[str, Any]] = []

    async def handler(**kwargs: Any) -> str:
        seen.append(kwargs)
        return "OK"

    tool = Tool(
        name="kw2",
        description="d",
        parameters={
            "type": "object",
            "properties": {"class": {"type": "string"}, "value": {"type": "string"}},
        },
        run=_never_called,
    )
    wrapper = mcp_server._make_signature_wrapper(tool, handler)
    assert await wrapper(value="v") == "OK"
    assert seen == [{"value": "v"}]


# ── handler delegation + structured denial ──────────────────────────────────


async def _never_called(**kwargs: Any) -> str:  # pragma: no cover - guard
    raise AssertionError("tool body must not run in this scenario")


async def test_handler_delegates_to_run_sandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_run_sandboxed(tool: Tool, **kwargs: Any) -> str:
        calls.append({"tool": tool.name, **kwargs})
        return "TOOL_RESULT"

    monkeypatch.setattr(mcp_server, "run_sandboxed", fake_run_sandboxed)

    tool = Tool(
        name="calculator",
        description="d",
        parameters={"type": "object", "properties": {"expression": {"type": "string"}}},
        run=_never_called,
    )
    handler = mcp_server.make_tool_handler(tool)
    result = await handler(expression="1+1")

    assert result == "TOOL_RESULT"
    assert calls == [{"tool": "calculator", "expression": "1+1"}]


async def test_handler_denies_disabled_tool_without_delegating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool the policy disables at call time returns a denial, no execution."""
    calls: list[str] = []

    async def fake_run_sandboxed(tool: Tool, **kwargs: Any) -> str:
        calls.append(tool.name)  # must never be reached
        return "SHOULD_NOT_HAPPEN"

    monkeypatch.setattr(mcp_server, "run_sandboxed", fake_run_sandboxed)
    # Deny the tool via the policy choke point.
    monkeypatch.setattr(mcp_server, "is_tool_enabled", lambda name: False)

    tool = Tool(
        name="calculator",
        description="d",
        parameters={"type": "object", "properties": {}},
        run=_never_called,
    )
    result = await mcp_server.make_tool_handler(tool)()

    assert calls == []  # run_sandboxed was NOT called
    payload = json.loads(result)
    assert payload["status"] == "denied"
    assert payload["tool"] == "calculator"
    assert "deny-by-default" in payload["message"]


async def test_handler_denies_when_tool_flag_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if policy says yes, an enabled=False tool is denied by the handler."""
    calls: list[str] = []

    async def fake_run_sandboxed(tool: Tool, **kwargs: Any) -> str:
        calls.append(tool.name)
        return "SHOULD_NOT_HAPPEN"

    monkeypatch.setattr(mcp_server, "run_sandboxed", fake_run_sandboxed)
    monkeypatch.setattr(mcp_server, "is_tool_enabled", lambda name: True)

    tool = Tool(
        name="run_code",
        description="d",
        parameters={"type": "object", "properties": {}},
        run=_never_called,
        enabled=False,
    )
    payload = json.loads(await mcp_server.make_tool_handler(tool)())

    assert calls == []
    assert payload["status"] == "denied"


async def test_handler_turns_run_sandboxed_exception_into_structured_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(tool: Tool, **kwargs: Any) -> str:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(mcp_server, "run_sandboxed", boom)
    monkeypatch.setattr(mcp_server, "is_tool_enabled", lambda name: True)

    tool = Tool(
        name="calculator",
        description="d",
        parameters={"type": "object", "properties": {}},
        run=_never_called,
    )
    payload = json.loads(await mcp_server.make_tool_handler(tool)())

    assert payload["status"] == "error"
    assert "kaboom" in payload["reason"]


# ── lazy import / missing-SDK path ──────────────────────────────────────────


def test_module_imports_without_sdk() -> None:
    """Importing the adapter must never require the mcp SDK (already imported)."""
    assert hasattr(mcp_server, "build_mcp_server")


def test_factory_raises_clear_error_without_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no SDK available the factory raises MCPAdapterError, not ImportError."""
    import builtins

    real_import = builtins.__import__

    def blocked_import(name: str, *args: Any, **kwargs: Any):
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)

    with pytest.raises(mcp_server.MCPAdapterError) as excinfo:
        mcp_server.build_mcp_server()
    assert "mcp" in str(excinfo.value)
    assert "MCPServer" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, ModuleNotFoundError)
