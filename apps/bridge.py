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
    format_preferences,
    retrieve_chunks,
)
from apps.skills import list_user_skills, render_skills
from core.agent.executor import realtime_hint
from core.tools.base import run_sandboxed
from core.tools.registry import ToolRegistry

log = structlog.get_logger("apps.bridge")

_OLLAMA_DOWN_NOTICE = "দুঃখিত, লোকাল এআই মডেল (Ollama) এই মুহূর্তে সাড়া দিচ্ছে না। একটু পরে আবার চেষ্টা করুন।"


async def deterministic_reply(
    deps: Any,
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    text: str,
    registry: ToolRegistry,
) -> str | None:
    """Answer without the LLM when possible; ``None`` means "no deterministic answer".

    Order of preference: memory ground-truth recall, then a single tool that can
    be answered verbatim (time / weather / code). Web search cannot be answered
    without synthesis, so it yields ``None`` (caller returns the notice).
    """
    category = detect_memory_query(text)
    if category is not None:
        answer = await answer_memory_query(session, user_id, conversation_id, category)
        if answer is not None:
            return answer

    # Deterministic single-tool replies (time, weather, simple arithmetic).
    hint = realtime_hint(text)
    if hint == "get_current_time":
        tool = registry.get(hint)
        if tool is not None:
            return f"[{hint}] {await run_sandboxed(tool)}"

    if hint == "get_weather":
        location_match = re.search(
            r"([\u0980-\u09FF]{2,}|[A-Za-z]{2,})\s*(?:তে|য়|এ)?\s*(?:আবহাওয়া|weather)", text
        )
        if location_match:
            tool = registry.get(hint)
            if tool is not None:
                return f"[{hint}] {await run_sandboxed(tool, location=location_match.group(1))}"

    expression = re.search(r"(-?\d+(?:\.\d+)?)\s*([+\-*/x×])\s*(-?\d+(?:\.\d+)?)", text)
    if expression:
        left, op, right = expression.groups()
        tool = registry.get("run_code")
        if tool is not None:
            code = f"print({left} {op.replace('x', '*').replace('×', '*')} {right})"
            return f"[run_code] {await run_sandboxed(tool, code=code)}"
    return None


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
        lines = [f"[{'User' if m['role'] == 'user' else 'Bot'}]: {m['content']}" for m in recent]
        parts.append("[Recent Conversation]\n" + "\n".join(lines))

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
