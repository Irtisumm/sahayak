"""The four Phase-1 builtin tools (owner requirement, Step 3).

get_current_time / get_weather / web_search / run_code — all keyless/free and
bounded by the 10 s tool cap (:class:`core.tools.base.Tool`). Network tools
accept an injected ``httpx`` transport so tests never touch the internet.
``run_code`` executes in an isolated subprocess (``-I``, minimal env, no
stdin, output-capped, hard-killed at timeout) — best-effort Phase-1 sandbox;
the full Docker sandbox arrives with the executor work (PROJECT_PLAN 4.4.8).
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from core.tools.base import Tool

log = structlog.get_logger("core.tools.builtin")

_TIMEOUT = 10.0
_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_BN_WEEKDAYS = [
    "সোমবার",
    "মঙ্গলবার",
    "বুধবার",
    "বৃহস্পতিবার",
    "শুক্রবার",
    "শনিবার",
    "রবিবার",
]
_WMO_BN = {
    0: "পরিষ্কার আকাশ",
    1: "প্রায় পরিষ্কার",
    2: "আংশিক মেঘলা",
    3: "মেঘলা",
    45: "কুয়াশা",
    48: "ঘন কুয়াশা",
    51: "গুঁড়ি গুঁড়ি বৃষ্টি",
    53: "গুঁড়ি গুঁড়ি বৃষ্টি",
    55: "ঘন গুঁড়ি বৃষ্টি",
    56: "ঠান্ডা গুঁড়ি বৃষ্টি",
    57: "ঠান্ডা ঘন গুঁড়ি বৃষ্টি",
    61: "হালকা বৃষ্টি",
    63: "মাঝারি বৃষ্টি",
    65: "ভারী বৃষ্টি",
    66: "বরফ মিশ্রিত বৃষ্টি",
    67: "ভারী বরফ মিশ্রিত বৃষ্টি",
    71: "হালকা তুষারপাত",
    73: "মাঝারি তুষারপাত",
    75: "ভারী তুষারপাত",
    77: "তুষারকণা",
    80: "হালকা বৃষ্টির ঝাপটা",
    81: "মাঝারি বৃষ্টির ঝাপটা",
    82: "প্রবল বৃষ্টির ঝাপটা",
    85: "তুষার ঝাপটা",
    86: "ভারী তুষার ঝাপটা",
    95: "বজ্রঝড়",
    96: "শিলাবৃষ্টিসহ বজ্রঝড়",
    99: "প্রবল শিলাবৃষ্টিসহ বজ্রঝড়",
}


def to_ascii_digits(text: str) -> str:
    return text.translate(_BN_DIGITS)


# ── get_current_time ────────────────────────────────────────────────────────


def format_local_time(now: datetime, tz_name: str) -> str:
    weekday = _BN_WEEKDAYS[now.weekday()]
    time_24h = now.strftime("%H:%M")
    date_bn = to_ascii_digits(now.strftime("%d/%m/%Y"))
    return f"আজ {weekday}, {date_bn}। সময়: {time_24h} ({tz_name})।"


async def _run_current_time(timezone: str = "Asia/Dhaka") -> str:
    tz_name = to_ascii_digits(str(timezone)).strip() or "Asia/Dhaka"
    try:
        zone = ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError(f"অজানা টাইমজোন: {tz_name}") from exc
    return format_local_time(datetime.now(zone), tz_name)


get_current_time = Tool(
    name="get_current_time",
    description=(
        "Return the current date, time and day-of-week in a timezone. Use for "
        "any question about today, now, date or day-of-week (e.g. 'আজকে কী বার?')."
    ),
    parameters={
        "type": "object",
        "properties": {
            "timezone": {
                "type": "string",
                "description": "IANA timezone name (default: Asia/Dhaka)",
            }
        },
    },
    run=_run_current_time,
)


# ── get_weather ─────────────────────────────────────────────────────────────

_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


async def _run_weather(location: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    place = to_ascii_digits(str(location)).strip()
    if not place:
        raise ValueError("লোকেশন খালি")
    # Split the 10s tool cap: 4s for geocoding, 5s for the forecast, with one
    # fast retry on the forecast so a transient Open-Meteo blip fails rarely.
    async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport) as client:
        geo = (
            await client.get(
                _GEOCODE_URL,
                params={"name": place, "count": 1, "language": "bn"},
                timeout=httpx.Timeout(4.0, connect=4.0),
            )
        ).json()
        results = geo.get("results") or []
        if not results:
            return f"ত্রুটি: '{place}' নামের কোনো জায়গা খুঁজে পাইনি।"
        hit = results[0]
        lat, lon, name = hit["latitude"], hit["longitude"], hit.get("name", place)

        forecast: dict[str, Any] = {}
        params = {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
            "weather_code,wind_speed_10m",
        }
        for attempt in range(2):
            try:
                forecast = (
                    await client.get(_FORECAST_URL, params=params, timeout=httpx.Timeout(5.0))
                ).json()
                break
            except Exception:
                if attempt == 0:
                    continue
                raise
    current = forecast.get("current") or {}
    if not current:
        raise ValueError("weather payload missing 'current'")
    condition = _WMO_BN.get(int(current.get("weather_code", -1)), "অজানা অবস্থা")
    parts = [
        f"{name}: {to_ascii_digits(str(current.get('temperature_2m')))}°সে, {condition}",
        f"অনুভূত {to_ascii_digits(str(current.get('apparent_temperature')))}°সে",
        f"আর্দ্রতা {to_ascii_digits(str(current.get('relative_humidity_2m')))}%",
        f"বাতাস {to_ascii_digits(str(current.get('wind_speed_10m')))} কিমি/ঘ",
    ]
    return "। ".join(parts) + "।"


get_weather = Tool(
    name="get_weather",
    description="Current weather for a city (temperature, condition, humidity, wind).",
    parameters={
        "type": "object",
        "properties": {"location": {"type": "string", "description": "City name, e.g. Dhaka"}},
        "required": ["location"],
    },
    run=_run_weather,
)


# ── web_search ──────────────────────────────────────────────────────────────

_DDG_LITE_URL = "https://lite.duckduckgo.com/lite/"
_BING_URL = "https://www.bing.com/search"
_NEWS_RSS_URL = "https://news.google.com/rss/search"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
_TAG_RE = re.compile(r"<[^>]+>")
# DDG lite result rows (kept as last resort; DDG serves a bot challenge 202
# on many networks — live-verified 2026-12-12 — hence the fallback chain).
_DDG_RESULT_RE = re.compile(
    r'<a[^>]+class="result-link"[^>]*>(?P<title>.*?)</a>.*?'
    r'class="result-snippet"[^>]*>(?P<snippet>.*?)</td>',
    re.DOTALL,
)
_BING_TITLE_RE = re.compile(
    r'<h2><a[^>]+href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a></h2>', re.DOTALL
)
_BING_SNIPPET_RE = re.compile(r'<p class="b_lineclamp[^"]*"[^>]*>(?P<snippet>.*?)</p>', re.DOTALL)
_RSS_ITEM_RE = re.compile(r"<item>.*?</item>", re.DOTALL)
_RSS_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL)


def _parse_ddg_lite(html: str, limit: int = 5) -> list[str]:
    found: list[str] = []
    for match in _DDG_RESULT_RE.finditer(html):
        title = _TAG_RE.sub("", match.group("title")).strip()
        snippet = _TAG_RE.sub("", match.group("snippet")).strip()
        if title:
            found.append(f"- {title}: {snippet[:220]}")
        if len(found) >= limit:
            break
    return found


def _parse_bing(html: str, limit: int = 5) -> list[str]:
    titles = [
        _TAG_RE.sub("", match.group("title")).strip() for match in _BING_TITLE_RE.finditer(html)
    ]
    snippets = [
        _TAG_RE.sub("", match.group("snippet")).strip() for match in _BING_SNIPPET_RE.finditer(html)
    ]
    found: list[str] = []
    for index, title in enumerate(titles[:limit]):
        if not title:
            continue
        snippet = snippets[index] if index < len(snippets) else ""
        line = f"- {title}: {snippet[:220]}" if snippet else f"- {title}"
        found.append(line)
    return found


def _parse_news_rss(xml: str, limit: int = 5) -> list[str]:
    found: list[str] = []
    for item in _RSS_ITEM_RE.finditer(xml):
        match = _RSS_TITLE_RE.search(item.group(0))
        if match:
            title = _TAG_RE.sub("", match.group(1)).strip()
            if title and not title.startswith("Google News"):
                found.append(f"- (news) {title}")
        if len(found) >= limit:
            break
    return found


async def _run_web_search(query: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    q = to_ascii_digits(str(query)).strip()
    if not q:
        raise ValueError("সার্চ কোয়েরি খালি")
    failures: list[str] = []
    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        transport=transport,
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
    ) as client:
        sources: list[tuple[str, str, str, Callable[[str], list[str]]]] = [
            ("bing", "get", "সার্চ ফলাফল", _parse_bing),
            ("news", "get", "সংবাদ ফলাফল", _parse_news_rss),
            ("ddg", "post", "সার্চ ফলাফল", _parse_ddg_lite),
        ]
        for name, method, prefix, parser in sources:
            try:
                if method == "get" and name == "bing":
                    response = await client.get(_BING_URL, params={"q": q, "count": 8})
                elif method == "get":
                    response = await client.get(
                        _NEWS_RSS_URL,
                        params={"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"},
                    )
                else:
                    response = await client.post(_DDG_LITE_URL, data={"q": q})
                results = parser(response.text)
                if results:
                    return prefix + ":\n" + "\n".join(results)
                failures.append(f"{name}: empty")
            except Exception as exc:
                failures.append(f"{name}: {type(exc).__name__}")
    log.warning("web_search.all_sources_failed", detail="; ".join(failures))
    return "কোনো ফলাফল পাওয়া যায়নি।"


web_search = Tool(
    name="web_search",
    description=(
        "Search the web for real-time information (news, prices, current facts). "
        "Use for anything the model cannot know (e.g. current Bitcoin price)."
    ),
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string", "description": "Search query"}},
        "required": ["query"],
    },
    run=_run_web_search,
)


# ── run_code ────────────────────────────────────────────────────────────────

_STDOUT_CAP = 2000


async def _run_code(code: str) -> str:
    # Bengali digits are valid only as string content; normalise so simple
    # arithmetic written with ১২৩ still executes.
    source = to_ascii_digits(str(code))
    workdir = Path(tempfile.mkdtemp(prefix="sahayak_run_"))
    minimal_env = {
        "PATH": "/usr/bin:/bin:C:\\Windows\\System32:C:\\Windows",
        "SYSTEMROOT": "C:\\Windows",
        "TEMP": str(workdir),
        "TMP": str(workdir),
    }
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            source,
            cwd=workdir,
            env=minimal_env,
            stdin=subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=_TIMEOUT)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    finally:
        _cleanup(workdir)
    out = stdout.decode("utf-8", "replace").strip()
    err = stderr.decode("utf-8", "replace").strip()
    if process.returncode != 0:
        return f"কোডে ত্রুটি:\n{err[-800:]}"
    if not out:
        return "কোড চলেছে, কোনো আউটপুট নেই (print() ব্যবহার করুন)।"
    return "ফলাফল: " + out[:_STDOUT_CAP]


def _cleanup(workdir: Path) -> None:
    try:
        workdir.rmdir()
    except OSError:
        pass  # temp dir removed later by the OS; never block the reply on it


run_code = Tool(
    name="run_code",
    description=(
        "Execute a short Python snippet and return its stdout. Use for "
        "arithmetic and calculations (the code must print the result)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python code that prints the result"}
        },
        "required": ["code"],
    },
    run=_run_code,
)


def build_default_tools() -> list[Tool]:
    return [get_current_time, get_weather, web_search, run_code]


__all__ = [
    "build_default_tools",
    "format_local_time",
    "get_current_time",
    "get_weather",
    "run_code",
    "to_ascii_digits",
    "web_search",
]
