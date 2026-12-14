"""Centralized tool permission policy (Phase 01, Task D).

**Deny-by-default**: a tool runs only when it is explicitly listed here AND
its own ``Tool.enabled`` flag is true. The check lives in
``core.tools.base.run_sandboxed`` — the single execution choke point — so no
alternate path (executor loop, deterministic replies, skills) can bypass it.

``run_code`` (arbitrary host Python via subprocess) is DISABLED in production
until a verified isolated execution provider exists; the restricted
``calculator`` tool covers arithmetic without arbitrary code execution.
"""

from __future__ import annotations

_ENABLED_TOOLS: frozenset[str] = frozenset(
    {
        "get_current_time",
        "get_weather",
        "web_search",
        "calculator",
        # Sandboxed productivity tools (apps/productivity.py): every filesystem
        # operation is confined to the sandbox directory; write tools are
        # risk="medium" and still run only through run_sandboxed.
        "generate_markdown",
        "generate_csv",
        "list_sandbox_files",
        "read_sandbox_file",
        "write_sandbox_file",
    }
)


def is_tool_enabled(name: str) -> bool:
    """Deny-by-default: unknown tools are always denied."""
    return name in _ENABLED_TOOLS


def enabled_tools() -> list[str]:
    return sorted(_ENABLED_TOOLS)
