"""Chat executor: prompt-based tool calling (Phase 1 of Step 3).

gemma3:4b has no native function-calling template in Ollama, so the executor
runs a compact ReAct-style loop (PROJECT_PLAN.md 4.4.5, C9): the system prompt
declares the tools (registry.protocol_prompt()), the model answers either with
a JSON tool call or plain Bengali text, the executor runs the tool under its
sandbox (10 s cap), feeds the observation back, and returns the model's final
Bengali answer. Failures degrade gracefully: a broken tool yields an error
observation the model can apologise about, never a crash or a traceback.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import structlog

from core.models.llm_router import LLMResult
from core.tools.base import Tool, run_sandboxed
from core.tools.registry import ToolRegistry


class SupportsComplete(Protocol):
    """Structural type of the LLM surface the executor needs (LLMClient)."""

    async def complete(
        self,
        alias: Any,
        messages: list[dict[str, Any]],
        *,
        mode_override: str | None = None,
    ) -> LLMResult: ...


log = structlog.get_logger("core.agent.executor")

_MAX_TOOL_ROUNDS = 3
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

# Live failure 2026-12-12: gemma3:4b answered "আজকে কী বার?" with an invented
# weekday and "Bitcoin-এর দাম কত?" with "I can't use tools" — it ignored the
# system-prompt protocol entirely (no tool.call logged). As a safety net,
# real-time-flavoured questions get ONE corrective retry when the model
# answered directly. Pure guidance, not enforcement — the model still decides.
_HINTS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"কী বার|কোন বার|আজকের তারিখ|আজ কত|কয়টায়|সময় ক|what time|what day|today'?s date", re.I
        ),
        "get_current_time",
    ),
    (
        re.compile(
            r"দাম কত|দাম কেমন|মূল্য|রেট কত|আজকের .* (খবর|সংবাদ)|সর্বশেষ|latest|current price|price of|worth",
            re.I,
        ),
        "web_search",
    ),
    (re.compile(r"আবহাওয়া|weather", re.I), "get_weather"),
    (re.compile(r"\d\s*[+\-*/x×]\s*\d|গুণফল|যোগফল|বিয়োগফল|ভাগফল|কত হয়|calculate", re.I), "run_code"),
]


def realtime_hint(user_text: str) -> str | None:
    """Suggested tool for real-time-flavoured questions; None for plain chat."""
    for pattern, tool in _HINTS:
        if pattern.search(user_text):
            return tool
    return None


def _last_user_content(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content") or "")
    return ""


def parse_tool_call(text: str, registry: ToolRegistry) -> tuple[str, dict[str, Any]] | None:
    """Extract a JSON tool call from an LLM reply; None when it's a plain answer.

    Tolerates code fences, leading prose, and the ``name``/``args`` key
    aliases. Only a *known* tool name counts as a tool call — anything else is
    treated as the final answer so chatty JSON never gets executed.
    """
    candidates: list[str] = [text]
    candidates.extend(_JSON_FENCE_RE.findall(text))
    start = text.find("{")
    if start >= 0:
        candidates.append(text[start:])
    decoder = json.JSONDecoder()
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed, _ = decoder.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        name = str(parsed.get("tool") or parsed.get("name") or "").strip()
        tool = registry.get(name)
        if tool is None:
            continue
        arguments = parsed.get("arguments") or parsed.get("args") or parsed.get("parameters") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        return tool.name, arguments
    return None


async def chat_with_tools(
    llm: SupportsComplete,
    registry: ToolRegistry,
    messages: list[dict[str, Any]],
    *,
    mode_override: str | None = None,
) -> LLMResult:
    """Run the tool loop; returns the final answer with accumulated usage."""
    total_input = 0
    total_output = 0
    result = await llm.complete("smart", messages, mode_override=mode_override)
    total_input += result.input_tokens
    total_output += result.output_tokens

    # Safety net: a real-time question answered with no tool call at all gets
    # ONE corrective retry (live-verified failure mode on gemma3:4b).
    if parse_tool_call(result.text, registry) is None:
        hint = realtime_hint(_last_user_content(messages))
        if hint is not None:
            user_text = _last_user_content(messages)
            if hint == "web_search":
                example = json.dumps({"query": user_text[:80]}, ensure_ascii=False)
            elif hint == "run_code":
                example = '{"code": "print(<expression>)"}'
            elif hint == "get_weather":
                example = '{"location": "Dhaka"}'
            else:
                example = "{}"
            log.warning("tool.hint_retry", suggested=hint, reply=result.text[:80])
            result = await llm.complete(
                "smart",
                [
                    *messages,
                    {"role": "assistant", "content": result.text},
                    {
                        "role": "user",
                        "content": "ভুল হয়েছে — এই তথ্য তোমার মাথা থেকে আনা যাবে না। "
                        "আগে টুল ব্যবহার করো: শুধু এই JSON টুল-কল দাও → "
                        f'{{"tool": "{hint}", "arguments": {example}}}। '
                        "ফলাফল পেলে তারপর বাংলায় উত্তর দাও।",
                    },
                ],
                mode_override=mode_override,
            )
            total_input += result.input_tokens
            total_output += result.output_tokens

    for round_index in range(_MAX_TOOL_ROUNDS):
        call = parse_tool_call(result.text, registry)
        if call is None:
            return result.model_copy(
                update={"input_tokens": total_input, "output_tokens": total_output}
            )
        tool_name, arguments = call
        tool = registry.get(tool_name)
        if tool is None:  # pragma: no cover - parse_tool_call guarantees known
            break
        started = time.monotonic()
        observation = await run_sandboxed(tool, **arguments)
        log.info(
            "tool.call",
            tool=tool_name,
            round=round_index + 1,
            latency_ms=int((time.monotonic() - started) * 1000),
            ok=not observation.startswith("ত্রুটি"),
        )
        messages = [
            *messages,
            {"role": "assistant", "content": result.text},
            {
                "role": "user",
                "content": f"টুল ফলাফল ({tool_name}):\n{observation}\n\n"
                "এই ফলাফল ব্যবহার করে বাংলায় চূড়ান্ত উত্তর দাও। আর টুল দরকার হলে "
                "শুধু JSON টুল-কল দাও।",
            },
        ]
        result = await llm.complete("smart", messages, mode_override=mode_override)
        total_input += result.input_tokens
        total_output += result.output_tokens

    # The model kept emitting tool calls after the round cap: stop safely.
    log.warning("tool.round_cap_reached", rounds=_MAX_TOOL_ROUNDS)
    return result.model_copy(
        update={
            "text": "দুঃখিত, তথ্যটি এখন আনতে পারছি না। একটু পরে আবার চেষ্টা করুন।",
            "input_tokens": total_input,
            "output_tokens": total_output,
        }
    )


__all__ = ["Tool", "ToolRegistry", "chat_with_tools", "parse_tool_call", "realtime_hint"]
