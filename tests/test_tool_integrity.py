"""Tool integrity regression tests (Phase 01B Task C/D).

Owner-observed issues this file locks down:

1. Deterministic fast-path answers unambiguous time/weekday/arithmetic requests
   with NO LLM call (perf gate, issue 1).
2. A calculator reply must not leak date/time context from a previous turn
   (context isolation, issue 2).
3. Weather replies carry a visible source + observation timestamp, and a Bengali
   locative suffix ("ঢাকায়") is stripped before geocoding (issues 3).
4. Web-search replies carry per-result source URLs + a retrieval timestamp, and
   are explicitly framed as UNVERIFIED snippets - never verified prices (issue 4).
"""

from __future__ import annotations

import base64

import httpx

from apps.bridge import deterministic_tool_answer
from core.tools.base import run_sandboxed
from core.tools.builtin import _unwrap_redirect, get_weather, web_search
from core.tools.registry import build_default_registry

TZ = "Asia/Dhaka"


# ── source-URL unwrapping ───────────────────────────────────────────────────


def test_unwrap_redirect_decodes_bing_and_ddg_and_passthrough() -> None:
    target = "https://coinmarketcap.com/currencies/bitcoin/"
    enc = base64.urlsafe_b64encode(target.encode()).decode()
    bing = f"https://www.bing.com/ck/a?!&amp;&amp;p=xyz&amp;u=a1{enc}&amp;ntb=1"
    assert _unwrap_redirect(bing) == target

    ddg = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1"
    assert _unwrap_redirect(ddg) == "https://example.com/a?b=1"

    assert _unwrap_redirect("https://plain.example/x") == "https://plain.example/x"
    assert _unwrap_redirect("") == ""


# ── weather attribution + locative stripping ────────────────────────────────


def _weather_transport(expect_name: str | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if "geocoding-api" in str(request.url):
            name = request.url.params.get("name")
            if expect_name is not None:
                # Only the base name (suffix stripped) is a valid geocode query.
                if name != expect_name:
                    return httpx.Response(200, json={"results": []})
            return httpx.Response(
                200,
                json={"results": [{"name": "Dhaka", "latitude": 23.7, "longitude": 90.4}]},
            )
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-12-13T09:30",
                    "temperature_2m": 28.4,
                    "apparent_temperature": 31.2,
                    "relative_humidity_2m": 78,
                    "weather_code": 2,
                    "wind_speed_10m": 11.1,
                }
            },
        )

    return httpx.MockTransport(handler)


async def test_weather_reply_carries_source_attribution() -> None:
    out = await run_sandboxed(get_weather, location="ঢাকা", transport=_weather_transport())
    assert "তথ্যসূত্র: Open-Meteo" in out
    assert "2026-12-13T09:30" in out  # observation timestamp surfaced
    assert "UTC" in out


async def test_weather_locative_suffix_is_stripped_before_geocoding() -> None:
    # The transport only resolves the base name "ঢাকা"; a raw "ঢাকায়" would
    # return no results, so success proves the suffix was stripped.
    out = await run_sandboxed(
        get_weather, location="ঢাকায়", transport=_weather_transport(expect_name="ঢাকা")
    )
    assert out.startswith("Dhaka:")
    assert "তথ্যসূত্র" in out


# ── web_search attribution ──────────────────────────────────────────────────


def _bing_redirect(target: str) -> str:
    enc = base64.urlsafe_b64encode(target.encode()).decode()
    return f"https://www.bing.com/ck/a?!&&u=a1{enc}&ntb=1"


async def test_web_search_carries_source_urls_and_retrieval_time() -> None:
    target = "https://coinmarketcap.com/currencies/bitcoin/"
    html = (
        f'<h2><a href="{_bing_redirect(target)}">Bitcoin price today</a></h2>'
        '<p class="b_lineclamp4">Live price: $48,431 USD</p>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "bing.com" in (request.url.host or ""):
            return httpx.Response(200, text=html)
        return httpx.Response(202, text="challenge")

    out = await run_sandboxed(
        web_search, query="bitcoin price", transport=httpx.MockTransport(handler)
    )
    assert "retrieved" in out
    assert f"(source: {target})" in out
    assert "যাচাইকৃত নয়" in out  # honest "unverified snippets" framing


# ── deterministic fast-path + context isolation ─────────────────────────────


async def test_fast_path_answers_time_weekday_and_arithmetic() -> None:
    reg = build_default_registry(TZ)
    weekday = await deterministic_tool_answer("আজকে কী বার?", reg)
    clock = await deterministic_tool_answer("এখন কতটা বাজে?", reg)
    math = await deterministic_tool_answer("123 * 456 কত?", reg)
    assert weekday and "বার" in weekday and "2026" in weekday
    assert clock and "সময়" in clock  # clock phrasing is recognized (not LLM-routed)
    assert math is not None and math.startswith("[calculator]") and "56088" in math


async def test_arithmetic_reply_has_no_datetime_context_leak() -> None:
    """Owner issue 2: the calculator answer must not carry date/time bled from
    a previous request (the fast-path is session-free)."""
    reg = build_default_registry(TZ)
    reply = await deterministic_tool_answer("123 * 456 কত?", reg)
    assert reply is not None
    assert reply == "[calculator] ফলাফল: 56088"
    for tok in ["বার", "সোম", "মঙ্গল", "বুধ", "বৃহস", "শুক্র", "শনি", "রবি", "তারিখ", "সময়"]:
        assert tok not in reply


def test_fast_path_arithmetic_is_instant() -> None:
    """The bounded calculator fast-path is pure local work — a perf guard that
    completes in well under the 1s target (measured, not assumed)."""
    import asyncio
    import time

    reg = build_default_registry(TZ)

    async def run() -> float:
        start = time.perf_counter()
        await deterministic_tool_answer("9 * 9 কত?", reg)
        return (time.perf_counter() - start) * 1000.0

    assert asyncio.run(run()) < 1000.0
