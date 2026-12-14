"""MCP adapter exposing the Sahayak tool set over the Model Context Protocol.

Phase 02 workstream: bridge :mod:`core.tools` to the official ``mcp`` SDK
(2.x — ``mcp.server.mcpserver.MCPServer``; ``fastmcp`` no longer exists) so
external MCP clients can discover and call exactly the tools the Sahayak
permission policy allows.

Design guarantees
-----------------
* **Lazy SDK import.** The ``mcp`` SDK is imported *inside*
  :func:`build_mcp_server`, never at module import time. Importing this module
  therefore always succeeds, even on interpreters without the SDK (e.g. the
  Sahayak runtime venv today), and the failure is a clear, actionable error.
* **Policy is authoritative at every layer.** The exposed descriptor set is
  ``registry.enabled_tools()`` (which already applies ``Tool.enabled`` and
  :func:`core.tools.policy.is_tool_enabled`) *and* each name is re-checked
  against ``is_tool_enabled`` here — defence in depth. ``run_code`` can never
  be advertised.
* **No execution bypass.** Every MCP handler calls
  :func:`core.tools.base.run_sandboxed`, the single sanctioned execution choke
  point that re-checks the policy, enforces the timeout and converts failures
  into tool-error strings. The adapter never calls ``Tool.run`` directly.
* **Structured denials.** A policy denial returns a structured denial payload
  (``{"status": "denied", ...}``) — never an uncaught exception — so an MCP
  client sees a normal, interpretable result. The policy is re-read
  *dynamically* at call time (the policy module is imported inside the handler
  body, not bound at import time), so a policy flip applied after the server was
  built is honoured without re-registering the tool, and any error while
  checking the policy fails **closed** (structured denial, no execution).

The module has no side effects on import and needs no network to construct a
server.
"""

from __future__ import annotations

import importlib
import json
import keyword
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from core.tools.base import Tool, run_sandboxed
from core.tools.policy import is_tool_enabled
from core.tools.registry import ToolRegistry, build_default_registry

if TYPE_CHECKING:  # pragma: no cover - typing only, never executed at runtime
    # The mcp package is intentionally optional (absent from the Sahayak
    # runtime venv today), so it is not imported for typing either. The real
    # class is imported lazily inside build_mcp_server().
    MCPServer = Any

__all__ = [
    "MCPAdapterError",
    "MCPToolDescriptor",
    "build_mcp_server",
    "describe_tools",
    "make_tool_handler",
    "policy_check_indirect",
    "read_only_hint_for_risk",
    "select_exposed_tools",
]

# Risk tiers that are safe to advertise to an MCP client as read-only. A tool
# with any higher risk (e.g. "high") may still be *callable* if policy allows
# it, but must not claim ``readOnlyHint`` — the hint is a client-side trust
# signal and must never over-promise.
_READ_ONLY_RISKS: frozenset[str] = frozenset({"low", "read", "readonly", "read_only"})

# Marker used in every structured denial so clients/tests can branch on it.
_DENIAL_STATUS = "denied"


class MCPAdapterError(RuntimeError):
    """The MCP SDK is missing or the server could not be constructed."""


@dataclass(frozen=True)
class MCPToolDescriptor:
    """SDK-free description of one tool the adapter would expose.

    Kept separate from the SDK so tests and callers can inspect the exposure
    set and annotation mapping without the ``mcp`` package installed.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    read_only_hint: bool
    risk: str


def read_only_hint_for_risk(risk: str) -> bool:
    """Map a Sahayak risk tier to an MCP ``annotations.readOnlyHint``.

    Low-risk tools are read-only from the client's perspective; anything
    unknown or higher risk fails closed to ``False``.
    """
    return str(risk).strip().lower() in _READ_ONLY_RISKS


def select_exposed_tools(
    registry: ToolRegistry | None = None,
) -> list[Tool]:
    """Return the tools the adapter is allowed to expose, in policy order.

    ``registry.enabled_tools()`` already filters on ``Tool.enabled`` *and*
    ``policy.is_tool_enabled``; the second ``is_tool_enabled`` re-check guards
    against a registry that was mutated after construction, so the policy
    remains the single source of truth for what leaves this module.
    """
    reg = registry if registry is not None else build_default_registry()
    return [tool for tool in reg.enabled_tools() if is_tool_enabled(tool.name)]


def describe_tools(registry: ToolRegistry | None = None) -> list[MCPToolDescriptor]:
    """SDK-free descriptor list — the exact exposure set, no SDK needed."""
    return [
        MCPToolDescriptor(
            name=tool.name,
            description=tool.description,
            input_schema=dict(tool.parameters),
            read_only_hint=read_only_hint_for_risk(tool.risk),
            risk=tool.risk,
        )
        for tool in select_exposed_tools(registry)
    ]


def policy_check_indirect(tool_name: str) -> bool:
    """Call-time policy re-check that always sees the *current* policy.

    The policy module is resolved dynamically through :func:`importlib.import_module`
    (which consults ``sys.modules`` first), so two classes of change are honoured
    after the adapter was built:

    * a change to ``is_tool_enabled`` itself, and
    * a change that *replaces the module object* (``sys.modules`` swaps /
      reloads).

    The resolution must go through ``sys.modules``, not ``import x.y as z``:
    the latter binds ``getattr(x, "y")`` when the attribute still exists, so a
    ``sys.modules`` swap alone would keep serving the stale module here while
    :func:`core.tools.base.run_sandboxed` (a ``from ... import``) already sees
    the new one — the handler would then fall through to ``run_sandboxed`` and
    return its Bengali denial string instead of the structured MCP denial.

    Fails **closed**: any error while importing or evaluating the policy is
    treated as a denial (``False``), never as permission. The coarse module-level
    name is still checked too (:func:`_is_tool_allowed`), so monkeypatching
    ``mcp_server.is_tool_enabled`` for tests continues to work.
    """
    try:
        policy_module = importlib.import_module("core.tools.policy")

        return bool(policy_module.is_tool_enabled(tool_name))
    except Exception:  # pragma: no cover - defensive; policy is stdlib-only today
        return False


def _is_tool_allowed(tool_name: str) -> bool:
    """Deny-by-default policy decision that fails closed on any check error."""
    try:
        if not is_tool_enabled(tool_name):  # module-level binding (fake-friendly)
            return False
        return policy_check_indirect(tool_name)  # dynamic, flip-aware re-check
    except Exception:
        return False


def _denial_payload(tool_name: str, reason: str) -> str:
    """Structured, JSON-serialisable policy-denial result (never raises)."""
    return json.dumps(
        {
            "status": _DENIAL_STATUS,
            "tool": tool_name,
            "reason": reason,
            "message": (
                f"tool '{tool_name}' is disabled by the Sahayak tool permission "
                "policy (deny-by-default)"
            ),
        },
        ensure_ascii=False,
    )


def make_tool_handler(
    tool: Tool, *, registry: ToolRegistry | None = None
) -> Callable[..., Awaitable[str]]:
    """Build the async MCP handler for ``tool``.

    The handler:
      * re-checks the policy **at call time** (dynamically, so a post-build
        policy flip is seen) and on denial returns the structured denial payload
        without executing — the tool's ``run`` is never invoked;
      * fails **closed**: if the policy check itself raises, the structured
        denial is returned (with an error reason) and nothing executes;
      * only then delegates to :func:`run_sandboxed` — the sanctioned choke
        point that re-validates the policy, applies the timeout and turns
        failures into error strings.

    ``registry`` is optional and only used to resolve the tool's *current* body
    from the registry at call time (the registry can hold a newer ``Tool`` than
    the one registered with the MCP server, e.g. a swapped ``run``). The body is
    always executed through :func:`run_sandboxed`; policy is checked against the
    registered name, which is immutable in-flight.
    """

    def _current_tool() -> Tool:
        if registry is not None:
            try:
                found = registry.get(tool.name)
            except Exception:  # pragma: no cover - defensive
                found = None
            if found is not None:
                return found
        return tool

    async def handler(**kwargs: Any) -> str:
        if not tool.enabled or not _is_tool_allowed(tool.name):
            return _denial_payload(tool.name, "disabled by policy")
        current = _current_tool()
        if not current.enabled or not _is_tool_allowed(current.name):
            return _denial_payload(tool.name, "disabled by policy")
        try:
            return await run_sandboxed(current, **kwargs)
        except Exception as exc:  # run_sandboxed swallows tool errors, but a
            # caller override (e.g. a test monkeypatch that raises) must still
            # surface as a structured error rather than an MCP crash.
            return json.dumps(
                {
                    "status": "error",
                    "tool": tool.name,
                    "reason": str(exc)[:200],
                },
                ensure_ascii=False,
            )

    handler.__name__ = f"mcp_{tool.name}"
    handler.__doc__ = tool.description
    return handler


def _make_signature_wrapper(tool: Tool, handler: Any) -> Callable[..., Awaitable[str]]:
    """Wrap ``handler`` in a function with explicit parameters from the schema.

    The MCP SDK derives a tool's input validation model and JSON schema from
    the registered function's *signature*. Sahayak declares parameters as raw
    JSON schema, so we synthesise a function whose parameters mirror the
    schema's ``properties``; the adapter then overwrites the registered tool's
    ``parameters`` with the exact Sahayak schema so the wire format matches
    ``Tool.parameters`` byte-for-byte.

    Parameters default to ``None`` so optional properties (and fields the
    client omits) validate; required-ness is enforced by the schema we publish,
    not by Python.
    """
    props: dict[str, Any] = {}
    raw_props = tool.parameters.get("properties")
    if isinstance(raw_props, dict):
        # A schema property must become a valid, non-keyword Python parameter
        # name; str.isidentifier() alone accepts keywords (e.g. class/from),
        # which would make the exec() below raise SyntaxError.
        props = {
            str(k): v
            for k, v in raw_props.items()
            if str(k).isidentifier() and not keyword.iskeyword(str(k))
        }

    names = list(props)
    params_src = ", ".join(f"{n}=None" for n in names)
    call_args = ", ".join(f'"{n}": {n}' for n in names)
    # Build the source, then strip any parameters the caller did not supply so a
    # schema property the client omits is not forwarded as an explicit None.
    src = (
        f"async def _wrapper({params_src}):\n"
        "    _args = {"
        f"{call_args}"
        "}\n"
        "    _args = {k: v for k, v in _args.items() if v is not None}\n"
        "    return await _handler(**_args)\n"
    )
    namespace: dict[str, Any] = {"_handler": handler}
    exec(src, namespace)  # names filtered via isidentifier() + iskeyword() above
    wrapper = namespace["_wrapper"]
    wrapper.__name__ = f"mcp_{tool.name}"
    wrapper.__doc__ = tool.description
    return cast("Callable[..., Awaitable[str]]", wrapper)


def build_mcp_server(
    *,
    name: str = "sahayak-tools",
    registry: ToolRegistry | None = None,
    **server_kwargs: Any,
) -> MCPServer:
    """Construct an MCP server exposing the policy-enabled Sahayak tools.

    Imports the ``mcp`` SDK lazily so this module imports cleanly on
    interpreters without it. Raises :class:`MCPAdapterError` with an
    actionable message if the SDK (or its 2.x ``MCPServer`` API) is absent.

    ``server_kwargs`` are forwarded to ``MCPServer.__init__`` (e.g.
    ``version=...``, ``instructions=...``).
    """
    try:
        # Local imports keep this module import-safe on interpreters without the
        # SDK (the Sahayak runtime venv today). Types are unavailable at
        # type-check time for the same reason.
        from mcp.server.mcpserver import MCPServer
        from mcp.types import ToolAnnotations
    except Exception as exc:  # ModuleNotFoundError or an incompatible SDK
        raise MCPAdapterError(
            "The 'mcp' SDK (>=2.0, providing mcp.server.mcpserver.MCPServer) "
            "is not available on this interpreter. Install it into the runtime "
            "environment (e.g. `uv add mcp`) before starting the MCP adapter. "
            f"Underlying error: {exc!r}"
        ) from exc

    server = MCPServer(name=name, **server_kwargs)

    for tool in select_exposed_tools(registry):
        annotations = ToolAnnotations(readOnlyHint=read_only_hint_for_risk(tool.risk))
        wrapper = _make_signature_wrapper(tool, make_tool_handler(tool, registry=registry))
        # Register through the tool manager to obtain the mutable Tool record,
        # then publish the exact Sahayak JSON schema (the SDK otherwise derives
        # one from the synthesised signature, which omits descriptions).
        registered = server._tool_manager.add_tool(
            wrapper,
            name=tool.name,
            description=tool.description,
            annotations=annotations,
        )
        registered.parameters = dict(tool.parameters)

    return server
