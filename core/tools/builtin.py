"""The four Phase-1 builtin tools (owner requirement, Step 3).

get_current_time / get_weather / web_search / run_code — all keyless/free and
bounded by the 10 s tool cap (:class:`core.tools.base.Tool`). Network tools
accept an injected ``httpx`` transport so tests never touch the internet.
``run_code`` executes in an isolated subprocess (``-I``, minimal env, no
stdin, output-capped, hard-killed at timeout) — best-effort Phase-1 sandbox;
the full Docker sandbox arrives with the executor work (PROJECT_PLAN 4.4.8).
"""

from __future__ import annotations

import ast
import asyncio
import base64
import html
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace as dataclasses_replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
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
# Bengali locative suffix ("ঢাকায়"/"চট্টগ্রামে" → "ঢাকা"/"চট্টগ্রাম"): Open-Meteo
# geocoding only knows the base name, so strip it before the lookup.
_BN_LOCATIVE_RE = re.compile(r"(য়|এ|তে|ে)$")


async def _run_weather(location: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    raw = to_ascii_digits(str(location)).strip()
    if not raw:
        raise ValueError("লোকেশন খালি")
    stripped = _BN_LOCATIVE_RE.sub("", raw).strip()
    candidates = [stripped, raw] if stripped and stripped != raw else [raw]
    # Split the 10s tool cap: 4s for geocoding, 5s for the forecast, with one
    # fast retry on the forecast so a transient Open-Meteo blip fails rarely.
    async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport) as client:
        hit = None
        for place in candidates:
            geo = (
                await client.get(
                    _GEOCODE_URL,
                    params={"name": place, "count": 1, "language": "bn"},
                    timeout=httpx.Timeout(4.0, connect=4.0),
                )
            ).json()
            results = geo.get("results") or []
            if results:
                hit = results[0]
                break
        if hit is None:
            return f"ত্রুটি: '{raw}' নামের কোনো জায়গা খুঁজে পাইনি।"
        lat, lon, name = hit["latitude"], hit["longitude"], hit.get("name", raw)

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
    # Visible source attribution (owner requirement): the observation instant
    # Open-Meteo reports (UTC) so the user can judge freshness.
    observed = to_ascii_digits(str(current.get("time") or "—"))
    return "। ".join(parts) + f"। (তথ্যসূত্র: Open-Meteo, পর্যবেক্ষণ {observed} UTC)"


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
    r"<a(?=[^>]*class=[\"']result-link[\"'])(?=[^>]*href=\"(?P<url>[^\"]+)\")[^>]*>"
    r"(?P<title>.*?)</a>.*?"
    r"class=[\"']result-snippet[\"'][^>]*>(?P<snippet>.*?)</td>",
    re.DOTALL,
)
_BING_TITLE_RE = re.compile(
    r'<h2><a[^>]+href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a></h2>', re.DOTALL
)
_BING_SNIPPET_RE = re.compile(r'<p class="b_lineclamp[^"]*"[^>]*>(?P<snippet>.*?)</p>', re.DOTALL)
_RSS_ITEM_RE = re.compile(r"<item>.*?</item>", re.DOTALL)
_RSS_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL)
_RSS_LINK_RE = re.compile(r"<link>(.*?)</link>", re.DOTALL)


def _unwrap_redirect(href: str) -> str:
    """Resolve search-engine redirect links to their real destination URL.

    Bing wraps results as ``/ck/a?...&u=a1<base64url>``; DuckDuckGo lite uses
    ``//duckduckgo.com/l/?uddg=<urlencoded>``. Plain URLs pass through. Returns
    the original href unchanged when it cannot be decoded (never raises).
    """
    href = html.unescape(href).strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    try:
        query = parse_qs(urlparse(href).query)
        target = (query.get("u") or [""])[0]
        if target.startswith("a1"):
            padded = target[2:] + "=" * (-len(target[2:]) % 4)
            return base64.urlsafe_b64decode(padded).decode("utf-8", "replace")
        if query.get("uddg"):
            return query["uddg"][0]
    except Exception:
        return href
    return href


def _source_suffix(url: str) -> str:
    resolved = _unwrap_redirect(url)
    return f" (source: {resolved})" if resolved else ""


def _parse_ddg_lite(html: str, limit: int = 5) -> list[str]:
    found: list[str] = []
    for match in _DDG_RESULT_RE.finditer(html):
        title = _TAG_RE.sub("", match.group("title")).strip()
        snippet = _TAG_RE.sub("", match.group("snippet")).strip()
        if title:
            url = match.groupdict().get("url") or ""
            found.append(f"- {title}: {snippet[:220]}{_source_suffix(url)}")
        if len(found) >= limit:
            break
    return found


def _parse_bing(html: str, limit: int = 5) -> list[str]:
    matches = list(_BING_TITLE_RE.finditer(html))
    snippets = [
        _TAG_RE.sub("", match.group("snippet")).strip() for match in _BING_SNIPPET_RE.finditer(html)
    ]
    found: list[str] = []
    for index, match in enumerate(matches[:limit]):
        title = _TAG_RE.sub("", match.group("title")).strip()
        if not title:
            continue
        snippet = snippets[index] if index < len(snippets) else ""
        line = f"- {title}: {snippet[:220]}" if snippet else f"- {title}"
        found.append(line + _source_suffix(match.group("url")))
    return found


def _parse_news_rss(xml: str, limit: int = 5) -> list[str]:
    found: list[str] = []
    for item in _RSS_ITEM_RE.finditer(xml):
        match = _RSS_TITLE_RE.search(item.group(0))
        if not match:
            continue
        title = _TAG_RE.sub("", match.group(1)).strip()
        if title and not title.startswith("Google News"):
            link = _RSS_LINK_RE.search(item.group(0))
            url = html.unescape(link.group(1).strip()) if link else ""
            found.append(f"- (news) {title}{_source_suffix(url) if url else ''}")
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
                    retrieved = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M UTC")
                    # Honest framing (owner requirement): these are UNVERIFIED
                    # search snippets with their source URLs and retrieval time,
                    # never presented as confirmed figures.
                    header = f"{prefix} (retrieved {retrieved}; যাচাইকৃত নয় — সূত্র মিলিয়ে নিন):"
                    return header + "\n" + "\n".join(results)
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


# ── calculator (restricted arithmetic, Phase 01 Task D) ────────────────────

_ALLOWED_AST_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.USub,
    ast.UAdd,
)


_MAX_EXPR_LENGTH = 200
_MAX_AST_NODES = 100
_MAX_AST_DEPTH = 20
_MAX_LITERAL = 10**15
_MAX_EXPONENT = 1000
_MAX_INTERMEDIATE = 10**18


def _bounded_eval(node: ast.AST, depth: int, state: dict[str, int]) -> float:
    """Manually evaluate a whitelisted arithmetic AST with hard limits."""
    state["nodes"] += 1
    if state["nodes"] > _MAX_AST_NODES:
        raise ValueError("expression অতিরিক্ত বড়")
    if depth > _MAX_AST_DEPTH:
        raise ValueError("expression অতিরিক্ত গভীর")
    if isinstance(node, ast.Expression):
        return _bounded_eval(node.body, depth + 1, state)
    if isinstance(node, ast.Constant):
        value = node.value
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("শুধু সংখ্যা ব্যবহার করা যাবে")
        if abs(value) > _MAX_LITERAL:
            raise ValueError("সংখ্যা খুব বড়")
        return value
    if isinstance(node, ast.UnaryOp):
        operand = _bounded_eval(node.operand, depth + 1, state)
        result = -operand if isinstance(node.op, ast.USub) else +operand
    elif isinstance(node, ast.BinOp):
        left = _bounded_eval(node.left, depth + 1, state)
        right = _bounded_eval(node.right, depth + 1, state)
        if isinstance(node.op, ast.Pow):
            if abs(right) > _MAX_EXPONENT or abs(left) > 1000:
                raise ValueError("ঘাত (exponent) খুব বড়")
            result = left**right
        elif isinstance(node.op, ast.Add):
            result = left + right
        elif isinstance(node.op, ast.Sub):
            result = left - right
        elif isinstance(node.op, ast.Mult):
            result = left * right
        elif isinstance(node.op, ast.Div):
            result = left / right
        elif isinstance(node.op, ast.FloorDiv):
            result = left // right
        elif isinstance(node.op, ast.Mod):
            result = left % right
        else:
            raise ValueError(f"অনুমোদিত নয়: {type(node.op).__name__}")
    else:
        raise ValueError(f"অনুমোদিত নয়: {type(node).__name__}")
    if abs(result) > _MAX_INTERMEDIATE:
        raise ValueError("মধ্যবর্তী ফলাফল খুব বড়")
    return result


def safe_arithmetic(expression: str) -> str:
    """Evaluate arithmetic via a bounded AST walk — no arbitrary execution.

    Only numbers and ``+ - * / // % **`` with parentheses are allowed; length,
    node count, AST depth, literal size, exponents and intermediate results
    are all capped (Phase 01 review hardening).
    """
    source = to_ascii_digits(str(expression)).strip()
    if not source:
        raise ValueError("expression খালি")
    if len(source) > _MAX_EXPR_LENGTH:
        raise ValueError("expression খুব লম্বা")
    if re.search(r"\({10,}", source) or re.search(r"\){10,}", source):
        raise ValueError("বন্ধনী অতিরিক্ত গভীর")
    tree = ast.parse(source, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise ValueError(f"অনুমোদিত নয়: {type(node).__name__}")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise ValueError("শুধু সংখ্যা ব্যবহার করা যাবে")
    state = {"nodes": 0}
    result = _bounded_eval(tree, 0, state)
    return str(result)


async def _run_calculator(expression: str) -> str:
    value = safe_arithmetic(expression)
    return f"ফলাফল: {value}"


calculator = Tool(
    name="calculator",
    description=(
        "Evaluate an arithmetic expression (numbers, + - * / // % ** and "
        "parentheses only). Use for calculations instead of guessing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "expression": {"type": "string", "description": "Arithmetic expression, e.g. 123*456"}
        },
        "required": ["expression"],
    },
    run=_run_calculator,
)


# ── run_code (DISABLED in production — Phase 01 Task D) ────────────────────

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
        "Execute a short Python snippet on the host. DISABLED by the tool "
        "permission policy until a verified isolated execution provider exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python code that prints the result"}
        },
        "required": ["code"],
    },
    run=_run_code,
    enabled=False,
)


def build_default_tools(local_timezone: str = "Asia/Dhaka") -> list[Tool]:
    """Build the tool set; ``run_code`` is present but policy-disabled.

    The clock tool defaults to ``local_timezone`` (validated IANA name from
    settings) when the model does not pass an explicit timezone.
    """
    time_tool = dataclasses_replace(
        get_current_time,
        run=_make_time_runner(local_timezone),
    )
    return [time_tool, get_weather, web_search, calculator, run_code]


def _make_time_runner(default_timezone: str) -> Callable[..., Any]:
    async def _run(timezone: str | None = None) -> str:
        return await _run_current_time(timezone or default_timezone)

    return _run


__all__ = [
    "build_default_tools",
    "calculator",
    "format_local_time",
    "get_current_time",
    "get_weather",
    "run_code",
    "safe_arithmetic",
    "to_ascii_digits",
    "web_search",
]
