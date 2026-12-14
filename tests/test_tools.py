"""Tests for the Phase-1 tools, the tool-call parser and the executor loop.

Network tools receive a scripted httpx.MockTransport; run_code exercises a
real isolated subprocess. The loop is tested with a scripted LLM stub, so no
test needs Ollama or the internet.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace as dataclasses_replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from core.agent.executor import chat_with_tools, parse_tool_call, realtime_hint
from core.models.llm_router import LLMResult
from core.tools.base import run_sandboxed
from core.tools.builtin import (
    calculator,
    format_local_time,
    get_current_time,
    get_weather,
    run_code,
    web_search,
)
from core.tools.registry import build_default_registry

# ── get_current_time ────────────────────────────────────────────────────────


def test_format_local_time_bengali() -> None:
    # 2026-12-12 is a Saturday (শনিবার)
    now = datetime(2026, 12, 12, 18, 30, tzinfo=ZoneInfo("Asia/Dhaka"))
    out = format_local_time(now, "Asia/Dhaka")
    assert "শনিবার" in out
    assert "12/12/2026" in out
    assert "18:30" in out


async def test_current_time_tool_default_dhaka() -> None:
    out = await run_sandboxed(get_current_time)
    assert "Asia/Dhaka" in out
    assert any(
        day in out
        for day in (
            "শনিবার", "রবিবার", "সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার"
        )
    )


async def test_current_time_tool_bad_timezone_is_error_string() -> None:
    out = await run_sandboxed(get_current_time, timezone="Not/AZone")
    assert out.startswith("ত্রুটি")


# ── get_weather ─────────────────────────────────────────────────────────────


def _weather_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if "geocoding-api" in str(request.url):
            return httpx.Response(
                200,
                json={"results": [{"name": "Dhaka", "latitude": 23.7, "longitude": 90.4}]},
            )
        return httpx.Response(
            200,
            json={
                "current": {
                    "temperature_2m": 28.4,
                    "apparent_temperature": 31.2,
                    "relative_humidity_2m": 78,
                    "weather_code": 2,
                    "wind_speed_10m": 11.1,
                }
            },
        )

    return httpx.MockTransport(handler)


async def test_weather_tool_returns_bengali_conditions() -> None:
    out = await run_sandboxed(get_weather, location="ঢাকা", transport=_weather_transport())
    assert "Dhaka:" in out
    assert "28.4" in out  # numbers are ASCII via to_ascii_digits
    assert "আংশিক মেঘলা" in out
    assert "আর্দ্রতা" in out


async def test_weather_tool_unknown_place_is_error_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "geocoding-api" in str(request.url)
        return httpx.Response(200, json={"results": []})

    out = await run_sandboxed(
        get_weather, location="Nowhereville", transport=httpx.MockTransport(handler)
    )
    assert out.startswith("ত্রুটি")


# ── web_search ──────────────────────────────────────────────────────────────

_BING_HTML = (
    '<h2><a href="https://a">Bitcoin price today</a></h2>'
    '<p class="b_lineclamp4">Live price: $100,000 USD</p>'
    '<h2><a href="https://b">BTC markets</a></h2>'
    '<p class="b_lineclamp4">Markets rally</p>'
)
_DDG_HTML = (
    '<a rel="nofollow" class="result-link" href="https://x">Bitcoin price</a>'
    '<td class="result-snippet">Live price: $100,000</td>'
    '<a rel="nofollow" class="result-link" href="https://y">BTC today</a>'
    '<td class="result-snippet">Markets rally</td>'
)
_NEWS_XML = (
    "<rss><channel><title>Google News</title>"
    "<item><title>BTC surges to new high</title></item>"
    "<item><title>Markets digest the move</title></item>"
    "</channel></rss>"
)


def _search_transport(
    *,
    bing: str | None = _BING_HTML,
    news: str | None = _NEWS_XML,
    ddg: str | None = _DDG_HTML,
) -> httpx.MockTransport:
    """Route by host exactly like the real fallback chain hits the sources."""

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        if "bing.com" in host:
            body = bing
        elif "news.google.com" in host:
            body = news
        else:
            body = ddg
        if body is None:
            return httpx.Response(202, text="anomaly challenge")
        return httpx.Response(200, text=body)

    return httpx.MockTransport(handler)


async def test_web_search_bing_first() -> None:
    out = await run_sandboxed(web_search, query="Bitcoin price USD", transport=_search_transport())
    assert "Bitcoin price today" in out
    assert "$100,000" in out
    assert "সার্চ ফলাফল" in out
    assert "(source: https://a)" in out  # per-result source attribution
    assert "retrieved" in out  # retrieval timestamp
    assert out.count("- ") == 2


async def test_web_search_falls_back_to_news_rss_when_bing_empty() -> None:
    out = await run_sandboxed(
        web_search, query="Bitcoin price USD", transport=_search_transport(bing="<html></html>")
    )
    assert "(news) BTC surges to new high" in out
    assert "সংবাদ ফলাফল" in out


async def test_web_search_falls_back_to_ddg_when_bing_blocked() -> None:
    out = await run_sandboxed(
        web_search,
        query="Bitcoin price USD",
        transport=_search_transport(bing=None, news=None),  # 202 anomaly on both
    )
    assert "Bitcoin price" in out
    assert "$100,000" in out


async def test_web_search_no_results_is_message_not_error() -> None:
    out = await run_sandboxed(
        web_search, query="xyz", transport=_search_transport(bing="", news="", ddg="")
    )
    assert out == "কোনো ফলাফল পাওয়া যায়নি।"


# ── run_code (disabled) + calculator (restricted) — Phase 01 Task D ────────


async def test_run_code_is_denied_by_policy() -> None:
    """Unrestricted host code execution is disabled in production."""
    assert run_code.enabled is False
    out = await run_sandboxed(run_code, code="print(123 * 456)")
    assert "নিষ্ক্রিয়" in out
    assert "56088" not in out


async def test_unknown_tool_is_denied_by_default() -> None:
    hostile = dataclasses_replace(run_code, name="shell_exec", enabled=True)
    out = await run_sandboxed(hostile, code="print('pwned')")
    assert "নিষ্ক্রিয়" in out
    assert "pwned" not in out


async def test_calculator_arithmetic() -> None:
    out = await run_sandboxed(calculator, expression="123 * 456")
    assert "56088" in out


async def test_calculator_bengali_digits_normalised() -> None:
    out = await run_sandboxed(calculator, expression="১২৩ * ৪৫৬")
    assert "56088" in out


async def test_calculator_rejects_non_arithmetic() -> None:
    out = await run_sandboxed(calculator, expression="__import__('os').system('dir')")
    assert "অনুমোদিত নয়" in out or "সংখ্যা" in out
    assert "ফলাফল" not in out


async def test_calculator_division_error_is_error_string() -> None:
    out = await run_sandboxed(calculator, expression="1/0")
    assert out.startswith("ত্রুটি")


async def test_run_code_timeout_cap_enforced() -> None:
    with pytest.raises(ValueError, match="cap"):
        dataclasses_replace(run_code, timeout_seconds=60.0)


# ── parser ──────────────────────────────────────────────────────────────────


def test_parse_tool_call_plain_json() -> None:
    registry = build_default_registry()
    call = parse_tool_call('{"tool": "run_code", "arguments": {"code": "print(1+1)"}}', registry)
    assert call == ("run_code", {"code": "print(1+1)"})


def test_parse_tool_call_fenced_and_alias_keys() -> None:
    registry = build_default_registry()
    text = 'চিন্তা...\n```json\n{"name": "get_weather", "args": {"location": "Dhaka"}}\n```'
    assert parse_tool_call(text, registry) == ("get_weather", {"location": "Dhaka"})


def test_parse_tool_call_unknown_tool_is_plain_answer() -> None:
    registry = build_default_registry()
    text = '{"tool": "delete_everything", "arguments": {}}'
    assert parse_tool_call(text, registry) is None


def test_parse_tool_call_plain_bengali_is_none() -> None:
    assert parse_tool_call("নমস্কার! আমি সহায়ক। {not json}", build_default_registry()) is None


def test_registry_protocol_lists_enabled_tools_only() -> None:
    registry = build_default_registry()
    prompt = registry.protocol_prompt()
    for name in ("get_current_time", "get_weather", "web_search", "calculator"):
        assert name in prompt
    # run_code stays registered but policy-disabled: hidden from the model.
    assert set(registry.names) == {
        "get_current_time",
        "get_weather",
        "web_search",
        "calculator",
        "run_code",
    }
    assert "run_code" not in prompt
    assert {t.name for t in registry.enabled_tools()} == {
        "get_current_time",
        "get_weather",
        "web_search",
        "calculator",
    }


# ── executor loop ───────────────────────────────────────────────────────────


@dataclass
class _StubLLM:
    replies: list[str]
    calls: list[list[dict[str, Any]]]

    async def complete(self, alias: str, messages: list[dict[str, Any]], **_: Any) -> LLMResult:
        self.calls.append([dict(m) for m in messages])
        text = self.replies.pop(0)
        return LLMResult(text=text, model="stub", input_tokens=5, output_tokens=3, latency_ms=1)


async def test_loop_runs_tool_and_returns_final_bengali() -> None:
    llm = _StubLLM(
        replies=[
            '{"tool": "calculator", "arguments": {"expression": "123*456"}}',
            "১২৩ × ৪৫৬ = ৫৬০৮৮।",
        ],
        calls=[],
    )
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "123 * 456 কত?"}]
    )
    assert result.text == "১২৩ × ৪৫৬ = ৫৬০৮৮।"
    assert len(llm.calls) == 2
    observation = llm.calls[1][-1]["content"]
    assert "56088" in observation
    assert result.input_tokens == 10  # accumulated across both calls
    assert result.output_tokens == 6


async def test_loop_plain_answer_passes_through() -> None:
    llm = _StubLLM(replies=["নমস্কার!"], calls=[])
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "হ্যালো"}]
    )
    assert result.text == "নমস্কার!"
    assert len(llm.calls) == 1


async def test_loop_broken_tool_feeds_error_observation() -> None:
    llm = _StubLLM(
        replies=[
            '{"tool": "get_weather", "arguments": {"location": "Nowhereville XYZ"}}',
            "দুঃখিত, ওই জায়গার আবহাওয়া পাইনি।",
        ],
        calls=[],
    )
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "আবহাওয়া?"}]
    )
    assert "দুঃখিত" in result.text
    observation = llm.calls[1][-1]["content"]
    assert "ত্রুটি" in observation  # model saw the tool failure


async def test_loop_round_cap_returns_safe_message() -> None:
    llm = _StubLLM(replies=['{"tool": "get_current_time", "arguments": {}}'] * 4, calls=[])
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "সময়?"}]
    )
    assert "দুঃখিত" in result.text


async def test_loop_respects_mode_override() -> None:
    seen_modes: list[str | None] = []

    class _SpyLLM(_StubLLM):
        async def complete(
            self, alias: str, messages: list[dict[str, Any]], **kwargs: Any
        ) -> LLMResult:
            seen_modes.append(kwargs.get("mode_override"))
            return await super().complete(alias, messages, **kwargs)

    spy = _SpyLLM(replies=["ওকে"], calls=[])
    await chat_with_tools(
        spy, build_default_registry(), [{"role": "user", "content": "হ্যালো"}], mode_override="local"
    )
    assert seen_modes == ["local"]


# ── realtime hint + corrective retry (2026-12-12 live failure) ─────────────


def test_realtime_hint_matches_time_price_math_weather() -> None:
    assert realtime_hint("আজকে কী বার?") == "get_current_time"
    assert realtime_hint("আজ কয়টায় বাজে?") == "get_current_time"
    assert realtime_hint("Bitcoin-এর দাম কত?") == "web_search"
    assert realtime_hint("What time is it?") == "get_current_time"
    assert realtime_hint("ঢাকায় আবহাওয়া কেমন?") == "get_weather"
    assert realtime_hint("123 * 456 কত হয়?") == "calculator"
    assert realtime_hint("তুমি কে?") is None
    assert realtime_hint("ধন্যবাদ!") is None


async def test_loop_retries_with_correction_when_model_skips_tool() -> None:
    """Regression: gemma3 answered 'আজকে কী বার?' directly (invented weekday);
    the loop must detect the direct answer on a hinted question, send ONE
    corrective message, and then run the tool."""

    class _RetryLLM(_StubLLM):
        async def complete(self, alias, messages, **kwargs):
            self.calls.append([dict(m) for m in messages])
            if len(self.calls) == 1:
                text = self.replies.pop(0)  # hallucinated direct answer
            elif len(self.calls) == 2:
                last = messages[-1]["content"]
                assert "ভুল হয়েছে" in last and "get_current_time" in last
                text = '{"tool": "get_current_time", "arguments": {}}'
            else:
                last = messages[-1]["content"]
                assert "টুল ফলাফল" in last
                text = self.replies.pop(0)  # final Bengali answer
            return LLMResult(text=text, model="stub", input_tokens=2, output_tokens=1, latency_ms=1)

    llm = _RetryLLM(replies=["আজ বুধবার।", "আজ শনিবার, ১২ ডিসেম্বর ২০২৬।"], calls=[])
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "আজকে কী বার?"}]
    )
    assert "শনিবার" in result.text
    assert len(llm.calls) == 3  # direct attempt -> correction -> tool run -> final
    assert result.input_tokens == 6  # 3 calls x 2


async def test_loop_no_retry_without_hint() -> None:
    llm = _StubLLM(replies=["আমি সহায়ক।"], calls=[])
    result = await chat_with_tools(
        llm, build_default_registry(), [{"role": "user", "content": "তুমি কে?"}]
    )
    assert result.text == "আমি সহায়ক।"
    assert len(llm.calls) == 1  # no corrective round for plain chat
