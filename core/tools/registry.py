"""Tool registry (PROJECT_PLAN.md 4.4, C13).

Holds the available tools, resolves a parsed tool call to a :class:`Tool` and
renders the prompt-side protocol the LLM uses for prompt-based tool calling
(gemma3:4b has no native function-calling template in Ollama, so the system
prompt declares the tools and the model answers with a JSON tool call).
"""

from __future__ import annotations

import json
from typing import Any

from core.tools.base import Tool
from core.tools.builtin import build_default_tools

_PROTOCOL_TEMPLATE = """You can use tools for real-time information. When a tool is needed, reply with ONLY one JSON object and nothing else:
{{"tool": "<tool name>", "arguments": {{...}}}}
Available tools:
{tool_lines}
Rules:
- Use get_current_time for anything about today/date/time/day-of-week. NEVER answer day/date/time from memory — you have no clock.
- Use web_search for prices, news and current facts you cannot know. NEVER invent prices.
- After web_search, cite every source you relied on as a full absolute URL, including the https:// scheme. A bare domain is not valid attribution.
- Use get_weather for weather at a place.
- Use calculator for arithmetic and calculations (numbers and + - * / only).
- If no tool is needed, answer directly in Bengali — never output JSON then.
- After you receive a tool result, answer the user in Bengali using it; never show the JSON or the raw result text.
Examples:
User: আজকে কী বার?
Assistant: {{"tool": "get_current_time", "arguments": {{}}}}
User: ঢাকায় আবহাওয়া কেমন?
Assistant: {{"tool": "get_weather", "arguments": {{"location": "Dhaka"}}}}
User: Bitcoin-এর দাম কত?
Assistant: {{"tool": "web_search", "arguments": {{"query": "Bitcoin price USD"}}}}
User: 123 * 456 কত?
Assistant: {{"tool": "calculator", "arguments": {{"expression": "123 * 456"}}}}
User: তুমি কে?
Assistant: আমি সহায়ক, আপনার ব্যক্তিগত সহকারী।"""


class ToolRegistry:
    def __init__(self, tools: list[Tool]) -> None:
        self._tools: dict[str, Tool] = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("duplicate tool names in registry")

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(str(name).strip())

    def enabled_tools(self) -> list[Tool]:
        """Only policy-enabled tools (disabled ones are hidden from the model)."""
        from core.tools.policy import is_tool_enabled

        return [t for t in self._tools.values() if t.enabled and is_tool_enabled(t.name)]

    def protocol_prompt(self) -> str:
        tool_lines = "\n".join(
            f"- {tool.name}: {tool.description} arguments: "
            f"{json.dumps(tool.parameters.get('properties', {}), ensure_ascii=False)}"
            for tool in self.enabled_tools()
        )
        return _PROTOCOL_TEMPLATE.format(tool_lines=tool_lines)

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "risk": t.risk,
                "timeout": t.timeout_seconds,
                "enabled": t.enabled,
            }
            for t in self._tools.values()
        ]


def build_default_registry(local_timezone: str = "Asia/Dhaka") -> ToolRegistry:
    return ToolRegistry(build_default_tools(local_timezone))
