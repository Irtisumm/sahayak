"""Tool base contract (PROJECT_PLAN.md 4.4, C13 Tool Registry).

Every tool is a small, declarative object: name + JSON-schema parameters +
risk + timeout + an async ``run``. Execution always goes through
:func:`run_sandboxed`, which enforces the tool's timeout (10 s max per owner
requirement) and converts any failure into a Bengali error string the model
can react to — a tool failure must never crash the chat or leak a traceback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger("core.tools.base")

_MAX_TOOL_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[..., Awaitable[str]]
    timeout_seconds: float = _MAX_TOOL_TIMEOUT_SECONDS
    risk: str = "low"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.timeout_seconds > _MAX_TOOL_TIMEOUT_SECONDS:
            raise ValueError(
                f"tool '{self.name}' timeout {self.timeout_seconds}s exceeds the "
                f"{_MAX_TOOL_TIMEOUT_SECONDS}s cap"
            )


async def run_sandboxed(tool: Tool, **kwargs: Any) -> str:
    """Run ``tool`` under its timeout; failures become Bengali error strings."""
    try:
        return await asyncio.wait_for(tool.run(**kwargs), timeout=tool.timeout_seconds)
    except TimeoutError:
        log.warning("tool.timeout", tool=tool.name, timeout=tool.timeout_seconds)
        return f"ত্রুটি: {tool.name} সময়মতো শেষ হয়নি ({tool.timeout_seconds:.0f} সেকেন্ডের সীমা)।"
    except Exception as exc:
        log.warning("tool.error", tool=tool.name, error=str(exc)[:200])
        return f"ত্রুটি: {tool.name} কাজ করতে পারেনি ({str(exc)[:120]})।"
