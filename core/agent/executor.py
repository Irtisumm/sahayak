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
import unicodedata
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

# Bengali text arrives with two spellings of the same letters depending on the
# keyboard: the precomposed codepoint (e.g. য় U+09DF) or the base letter + nukta
# (য U+09AF + ় U+09BC). Unicode NFC does NOT compose these Indic forms (they are
# composition-excluded), so we fold explicitly. Live failure 2026-12-13: "এখন
# কয়টা বাজে?" written with the nukta form bypassed time hinting entirely.
_NUKTA_FOLDS = {
    "\u09af\u09bc": "\u09df",  # য+় → য় (YYA)
    "\u09a1\u09bc": "\u09dc",  # ড+় → ড় (RRA)
    "\u09a2\u09bc": "\u09dd",  # ঢ+় → ঢ় (RHA)
}
_ZW_RE = re.compile("[\u200b\u200c\u200d\ufeff]")


def fold_bengali(text: str) -> str:
    """Normalize Bengali spelling variants for robust intent matching.

    Folds base+nukta sequences to their precomposed codepoints, strips
    zero-width joiners, applies NFC, and collapses whitespace. ASCII/Latin text
    is unaffected, so this is safe to run over mixed Bengali/English input.
    """
    # Strip zero-width joiners FIRST: a ZWJ/ZWNJ between base য and nukta ় would
    # otherwise block the nukta fold below.
    folded = _ZW_RE.sub("", text)
    folded = unicodedata.normalize("NFC", folded)
    for base, composed in _NUKTA_FOLDS.items():
        folded = folded.replace(base, composed)
    return re.sub(r"\s+", " ", folded).strip()


# Live failure 2026-12-12: gemma3:4b answered "আজকে কী বার?" with an invented
# weekday and "Bitcoin-এর দাম কত?" with "I can't use tools" — it ignored the
# system-prompt protocol entirely (no tool.call logged). As a safety net,
# real-time-flavoured questions get ONE corrective retry when the model
# answered directly. Pure guidance, not enforcement — the model still decides.
#
# HINT patterns are Bengali-folded at compile time (see fold_bengali) so their
# literals match the folded input regardless of which spelling the author's
# editor/keyboard produced. Folding only collapses whitespace and folds nukta
# sequences; regex escapes like \s and \d are untouched.
def _folded(pattern: str, flags: int = re.I) -> re.Pattern[str]:
    return re.compile(fold_bengali(pattern), flags)


# Time/date class is matched against the WHOLE normalized message. Unanchored
# phrases also fired inside ordinary sentences ("সময় কম", "আজ কত টাকা খরচ",
# "What time did the train leave", quoted/meta questions, "What time is it in
# Tokyo?") and answered them with the local wall clock. Anchoring means only a
# direct clock/date question qualifies; compound, quoted, duration and other-city
# questions fall through to the normal pipeline.
_TIME_CORE = "|".join(
    [
        r"কয়টায়(?:\s*বাজে)?",
        r"(?:কয়টা|কতটা|কটা|কত)\s*বাজে",
        r"বাজে\s*কত",
        r"(?:এখন|বর্তমান)\s*সময়\s*(?:কত|বলুন)",
        r"(?:এখন|বর্তমান)\s*কত\s*সময়(?:\s*বাজে)?",
        r"সময়\s*বলুন",
        r"টাইম\s*কত",
        r"(?:what\s+time\s+is\s+it|what['’]?s\s+the\s+time|what\s+is\s+the\s+time|"
        r"tell\s+me\s+the\s+time|current\s+time|time\s+is\s+it)(?:\s+now)?",
        r"আজ(?:কে|কের)?\s*(?:কী|কি|কোন)\s*বার",
        r"কোন\s*বার",
        r"আজকের\s*তারিখ",
        r"আজ\s*কত\s*তারিখ",
        r"what\s+day(?:\s+is\s+it)?(?:\s+today)?",
        r"today['’]?s\s+date",
    ]
)
_TIME_PATTERN = (
    r"^(?:ঢাকায়\s*)?(?:(?:এখন|আজ|বর্তমানে)\s*)?"
    rf"(?:{_TIME_CORE})"
    r"(?:\s*(?:in\s+dhaka|ঢাকায়))?"
    r"(?:[\s?।!.,]*(?:please|plz|ধন্যবাদ|দয়া\s*করে|তো|বলো|বলুন))*"
    r"[\s?।!.,]*$"
)
# Explicit location in a clock question ("what is the time in Tokyo?", "লন্ডনে এখন
# কয়টা বাজে?"). The default timezone must never answer for a different place.
_TIME_LOCATION_RE = _folded(
    r"\bin\s+(?P<place>[a-z][a-z \-]{1,30}?)\s*[?.!]*\s*$"
    r"|(?P<bn_place>[\u0980-\u09ff]{2,})(?:য়|এ|তে|ে)\s+(?:এখন|বর্তমানে)?\s*"
    r"(?:কয়টা|কটা|কতটা|কত)\s*বাজে"
)
_DEFAULT_PLACES = frozenset({"dhaka", "ঢাকা", "bangladesh", "bd"})
# Clock question with an explicit place: "what is the time in Tokyo?", "লন্ডনে এখন
# কয়টা বাজে?". Routed to the time class so the location gate can answer honestly.
_TIME_WITH_PLACE_RE = _folded(
    r"^(?:(?:what\s+is|what['’]?s)\s+the\s+time\s+in\s+[a-z][a-z \-]{1,30}"
    r"|what\s+time\s+is\s+it\s+in\s+[a-z][a-z \-]{1,30}"
    r"|[\u0980-\u09ff]{2,}(?:য়|এ|তে|ে)\s+(?:এখন\s+)?(?:কয়টা|কটা|কতটা|কত)\s*বাজে)"
    r"\s*[?।!.]*\s*$"
)


def time_location(text: str) -> str | None:
    """Explicit non-default place named in a clock question, else None."""
    normalized = fold_bengali(text)
    match = _TIME_LOCATION_RE.search(normalized)
    if match is None:
        return None
    place = (match.group("place") or match.group("bn_place") or "").strip().lower()
    if not place or place in _DEFAULT_PLACES:
        return None
    return place


_HINTS: list[tuple[re.Pattern[str], str]] = [
    (_folded(_TIME_PATTERN), "get_current_time"),
    (_TIME_WITH_PLACE_RE, "get_current_time"),
    (
        _folded(
            r"দাম কত|দাম কেমন|মূল্য|রেট কত|আজকের .* (খবর|সংবাদ)|সর্বশেষ|latest|current price|price of|worth"
        ),
        "web_search",
    ),
    (_folded(r"আবহাওয়া|weather"), "get_weather"),
    (
        _folded(r"\d\s*[+\-*/x×]\s*\d|গুণফল|যোগফল|বিয়োগফল|ভাগফল|কত হয়|calculate"),
        "calculator",
    ),
]


def realtime_hint(user_text: str) -> str | None:
    """Suggested tool for real-time-flavoured questions; None for plain chat."""
    normalized = fold_bengali(user_text)
    for pattern, tool in _HINTS:
        if pattern.search(normalized):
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
            elif hint == "calculator":
                example = '{"expression": "123*456"}'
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
