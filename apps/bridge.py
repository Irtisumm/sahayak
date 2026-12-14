"""Hermes-style orchestration bridge (Step 5).

Puts the pieces in one clean pipeline and provides the deterministic layer the
chat handler falls back to when the local model is unavailable — so a real user
NEVER receives the ``[fake]`` echo (see ``core.models.llm_router.LLMUnavailable``).

Pipeline:  Incoming -> Identity/Auth -> Deterministic Fact Extraction
        -> Memory (profile + RAG recall) -> Skill/Tool Router
        -> Agent Brain (Ollama / future Hermes adapter) -> Safety-Net -> Outbox
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from apps.memory import (
    answer_memory_query,
    detect_memory_query,
    extract_preferences,
    find_fact_answer,
    format_preferences,
    personal_fact_query,
    retrieve_chunks,
)
from apps.skills import list_user_skills, render_skills
from core.agent.executor import fold_bengali, realtime_hint, time_location
from core.tools.base import run_sandboxed
from core.tools.registry import ToolRegistry

log = structlog.get_logger("apps.bridge")

_OLLAMA_DOWN_NOTICE = "দুঃখিত, লোকাল এআই মডেল (Ollama) এই মুহূর্তে সাড়া দিচ্ছে না। একটু পরে আবার চেষ্টা করুন।"


async def deterministic_recall_answer(
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    text: str,
) -> str | None:
    """Session-based deterministic memory recall; ``None`` = no stored answer.

    Covers structured personal-memory queries (name/location/profile/recent)
    and arbitrary learned facts. Never fabricates: unknown facts return None
    and the caller answers honestly.
    """
    category = detect_memory_query(text)
    if category is not None:
        answer = await answer_memory_query(session, user_id, conversation_id, category)
        if answer is not None:
            return answer

    # General (arbitrary-key) fact recall — deterministic, never fabricated.
    return await find_fact_answer(session, user_id, text)


_OTHER_PLACE_REPLY = (
    "আমি শুধু ঢাকার সময় জানি। অন্য শহরের সময় এখন বলতে পারছি না — "
    "সেই শহরের সময়ের জন্য অনুগ্রহ করে অন্য উৎস দেখুন।"
)
_COMPOUND_REPLY = "একসাথে কয়েকটি বিষয় জিজ্ঞাসা করেছেন। অনুগ্রহ করে প্রতিটি প্রশ্ন আলাদা করে লিখুন।"


def _has_clock_phrase(text: str) -> bool:
    """True when a clock phrase appears ANYWHERE in the message, not just first.

    ``realtime_hint`` returns only the first matching class, so a calculator or
    weather phrase can shadow a trailing clock question. This scan is independent
    of hint priority, which is what prevents silent truncation.
    """
    normalized = fold_bengali(text)
    return any(_clock_scan(pattern).search(normalized) for pattern in _CLOCK_SCAN_PATTERNS)


_CLOCK_SCAN_PATTERNS = (
    r"কয়টা\s*বাজে|কটা\s*বাজে|কতটা\s*বাজে|কত\s*বাজে|কয়টায়|বাজে\s*কত",
    r"এখন\s*সময়|বর্তমান\s*সময়|এখন\s*কত\s*সময়|সময়\s*বলুন",
    r"what\s+time|current\s+time|tell\s+me\s+the\s+time|time\s+is\s+it",
)


def _clock_scan(pattern: str) -> re.Pattern[str]:
    # Fold the pattern like the classifier does, so the precomposed য় (U+09DF)
    # in the text matches the য + nukta spelling written in the pattern.
    return re.compile(fold_bengali(pattern), re.I)


def is_compound_request(text: str) -> bool:
    """Public entry point: True when a message mixes intents (see ``_is_compound``)."""
    return _is_compound(text)


def _is_compound(text: str) -> bool:
    """A clock phrase plus any other recognised intent in one message.

    A clock phrase alone is single-intent; a clock phrase next to arithmetic,
    weather, search, a memory question or a personal-fact statement is compound
    and must reach the normal pipeline instead of being partially answered.
    """
    if not _has_clock_phrase(text):
        return False
    normalized = fold_bengali(text)
    has_other_tool = any(
        _clock_scan(pattern).search(normalized)
        for pattern in (
            r"আবহাওয়া|weather",
            r"দাম কত|রেট কত|latest|price",
            r"\d\s*[+\-*/x×]\s*\d",
        )
    )
    has_memory = detect_memory_query(text) is not None or personal_fact_query(text) is not None
    has_learn = bool(extract_preferences(text))
    # Structural rule: a clock phrase that is NOT the whole message is compound.
    # Learn detectors can miss a statement clause (e.g. "আমার নাম জাহিদ, এখন কয়টা
    # বাজে?" learns nothing), so the clause count, not a detector, decides here.
    has_extra_clause = bool(_EXTRA_CLAUSE_RE.search(normalized_text(text)))
    return has_other_tool or has_memory or has_learn or has_extra_clause


_EXTRA_CLAUSE_RE = re.compile(r"[,;।]|\s(?:এবং|আর|and)\s", re.IGNORECASE)


def normalized_text(text: str) -> str:
    return fold_bengali(text)


async def deterministic_local_answer(text: str, registry: ToolRegistry) -> str | None:
    """Pure-local deterministic replies: current clock + arithmetic.

    Reads the clock at call time (never a cached/reused value) and runs the
    bounded calculator - no network, no database, so it is safe to call INSIDE
    a short DB transaction. Weather (network) is deliberately excluded here and
    handled by ``deterministic_tool_answer`` outside any open transaction.

    Safety rules: a clock question naming another place returns an honest
    clarification (never the default-zone clock), and a message that mixes a
    clock phrase with another intent is NOT answered here, so nothing is
    silently dropped.
    """
    # Compound guard applies to EVERY local path: a message mixing a clock phrase
    # with arithmetic, weather, a memory question or a personal-fact statement is
    # not answered here, so no part of it is silently dropped.
    if _is_compound(text):
        return None

    hint = realtime_hint(text)
    if hint == "get_current_time":
        if time_location(text) is not None:
            return _OTHER_PLACE_REPLY
        tool = registry.get(hint)
        if tool is not None:
            return await run_sandboxed(tool)

    expression = re.search(r"(-?\d+(?:\.\d+)?)\s*([+\-*/x×])\s*(-?\d+(?:\.\d+)?)", text)
    if expression:
        left, op, right = expression.groups()
        tool = registry.get("calculator")
        if tool is not None:
            expr = f"{left} {op.replace('x', '*').replace('×', '*')} {right}"
            return f"[calculator] {await run_sandboxed(tool, expression=expr)}"
    return None


async def deterministic_tool_answer(text: str, registry: ToolRegistry) -> str | None:
    """Session-free deterministic single-tool replies (time/weather/arithmetic).

    Returns a grounded tool answer (with source attribution) or None when the
    request is not an unambiguous single-tool intent — ambiguous or compound
    requests fall through to the normal agent pipeline. Weather needs the
    network, so callers must invoke this OUTSIDE any open DB transaction.
    """
    local = await deterministic_local_answer(text, registry)
    if local is not None:
        return local

    if realtime_hint(text) == "get_weather":
        location_match = re.search(
            r"([\u0980-\u09FF]{2,}|[A-Za-z]{2,})\s*(?:তে|য়|এ)?\s*(?:আবহাওয়া|weather)", text
        )
        if location_match:
            tool = registry.get("get_weather")
            if tool is not None:
                return await run_sandboxed(tool, location=location_match.group(1))
    return None


async def deterministic_reply(
    deps: Any,
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    text: str,
    registry: ToolRegistry,
) -> str | None:
    """Legacy combined entry (recall + tools) for direct callers/tests."""
    recall = await deterministic_recall_answer(session, user_id, conversation_id, text)
    if recall is not None:
        return recall
    return await deterministic_tool_answer(text, registry)


async def assemble_context_block(
    session: AsyncSession,
    user_id: object,
    prefs: dict[str, str],
    text: str,
    recent: list[dict[str, str]],
) -> str:
    """Build the compact memory context injected into the system prompt."""
    parts: list[str] = []
    if prefs:
        parts.append("[User Profile]\n" + format_preferences(prefs).removeprefix("User info: "))

    chunks = await retrieve_chunks(session, user_id, text, limit=3)
    if chunks:
        parts.append("[Relevant Past Memory]\n" + "\n".join(chunks))

    if recent:
        # Memory integrity (Phase 01 A/B): forgotten topics AND superseded
        # values are suppressed even from raw recent turns - stale lines must
        # not silently restore an outdated fact into the prompt.
        from apps.memory import load_forgotten_keys, sanitize_memory_text

        forgotten = await load_forgotten_keys(session, user_id)
        lines = [f"[{'User' if m['role'] == 'user' else 'Bot'}]: {m['content']}" for m in recent]
        sanitized = sanitize_memory_text("\n".join(lines), prefs, forgotten)
        if sanitized.strip():
            parts.append("[Recent Conversation]\n" + sanitized)

    # Phase 02: structured + episodic knowledge block (tombstone-filtered, and it
    # reports its own retrieval mode so a degraded keyword-only run is labelled).
    from apps.memory_v2 import knowledge_block

    kb = await knowledge_block(session, user_id, text)
    if kb:
        parts.append(kb)

    return "" if not parts else "\n\n".join(parts)


async def render_memory_status(deps: Any, session: AsyncSession, user_id: object) -> str:
    """The ``/memory`` (or ``আমার মেমোরি দেখাও``) reply."""
    from sqlalchemy import func, select

    from core.db.models import MemoryChunk, Message

    prefs = await load_prefs_dict(session, user_id)
    profile = ", ".join(f"{k}={v}" for k, v in prefs.items()) or "—"
    message_count = (
        await session.execute(
            select(func.count()).select_from(Message).where(Message.conversation_id.is_not(None))
        )
    ).scalar_one()
    chunk_count = (
        await session.execute(select(func.count()).select_from(MemoryChunk))
    ).scalar_one()
    skills = await list_user_skills(session, user_id)

    lines = [
        "আপনার মেমোরি:",
        f"- প্রোফাইল: {profile}",
        f"- সংরক্ষিত বার্তা: {message_count}",
        f"- মেমোরি চাংক: {chunk_count}",
        render_skills(skills).replace("সক্রিয় স্কিল:\n", "- "),
    ]
    return "\n".join(lines)


async def load_prefs_dict(session: AsyncSession, user_id: object) -> dict[str, str]:
    from apps.memory import load_preferences

    return await load_preferences(session, user_id)
