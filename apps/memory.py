"""Persistent memory: profile (with provenance), deterministic recall, RAG.

Layers (Step 5 — "LLM weights are NOT permanent memory"):

- **Structured profile** (``user_prefs``): the user's preferred name, home
  location, profession, interests and custom key/values, each with provenance
  (``source_text``, ``confidence``).
- **Hybrid short-term** (``messages``): the last-N turns, injected as chat
  roles.
- **Episodic chunks** (``memory_chunks``): older turns compressed into keyword
  searchable chunks so nothing is lost when pruning.

Every read/write is per-user and failure-tolerant. Deterministic recall
(:func:`detect_memory_query` / :func:`answer_memory_query`) guarantees exact
answers for name/location/profile/recent-history questions straight from
SQLite — no LLM, no hallucination.
"""

from __future__ import annotations

import re
from datetime import datetime

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import MemoryChunk, Message, UserPreference

log = structlog.get_logger("apps.memory")

_WH_STOPS = {"কী", "কি", "কোথায়", "কোথা", "কাকে", "কেউ", "কোন", "কখন"}
_LOCATIVE_RE = re.compile(r"(য়|এ|তে|ে)$")

_NAME_RES = [
    re.compile(r"আমার\s+নাম\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)"),
    re.compile(r"আমাকে\s+([^\s,।?]+)\s*(?:বলে|নামে)?\s*ডাক(?:বে|বো|বেন|ো|ে)"),
    re.compile(r"আমি\s+([^\s,।?]+)\s+বলছি"),
    re.compile(r"my name is\s+([A-Za-z][^\s,।?]*)", re.I),
]
_LOCATION_RES = [
    re.compile(r"আমি\s+(?:এখন\s+)?([^\s,।?]+?)(?:তে|য়|এ|ে)\s+থাকি"),
    re.compile(r"আমার\s+(?:শহর|বাসা|বাড়ি|ঠিকানা)\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)"),
    re.compile(r"(?:i live in|I live in)\s+([A-Za-z][^\s,।?]*)", re.I),
]
_PROFESSION_RES = [
    re.compile(r"আমি\s+(?:একজন|একটা)\s+([^\s,।?]+)"),
    re.compile(r"আমি\s+([^\s,।?]+?)\s+হিসেবে\s+কাজ\s+করি"),
]
_INTEREST_RES = [
    re.compile(r"আমার\s+([^\s,।?]+)\s+পছন্দ"),
    re.compile(r"আমি\s+([^\s,।?]+?)\s+ভালোবাসি"),
    re.compile(r"আমি\s+([^\s,।?]+)\s+পছন্দ\s+করি"),
]
_UPDATE_NAME_RE = re.compile(r"আমার\s+নাম\s+(?:বদলে|বদলে দিয়ে|বদলে দাও|রেখে|রাখো|এখন)\s*([^\s,।?]+)")
_FORGET_LOCATION_RE = re.compile(r"ভুলে\s+যাও\s+(?:আমি\s+)?(?:কোথায়\s+থাকি|আমার\s+(?:বাসা|বাড়ি|ঠিকানা))")


def _normalize_location(loc: str) -> str:
    return _LOCATIVE_RE.sub("", loc.strip())


def extract_preferences(text: str) -> dict[str, str]:
    """Deterministically learn facts from a statement; ``{}`` for questions."""
    if "?" in text:
        return {}
    prefs: dict[str, str] = {}

    # Forget: "ভুলে যাও আমি কোথায় থাকি" -> delete signal (empty value).
    if _FORGET_LOCATION_RE.search(text):
        prefs["শহর"] = ""
    else:
        for pattern in _LOCATION_RES:
            match = pattern.search(text)
            if match:
                loc = match.group(1)
                if loc not in _WH_STOPS:
                    prefs["শহর"] = _normalize_location(loc)
                    break

    name_update = _UPDATE_NAME_RE.search(text)
    if name_update:
        value = name_update.group(1)
        if value not in _WH_STOPS:
            prefs["নাম"] = value
    else:
        for pattern in _NAME_RES:
            match = pattern.search(text)
            if match:
                value = match.group(1)
                if value and value not in _WH_STOPS:
                    prefs["নাম"] = value.strip()
                break

    for pattern in _PROFESSION_RES:
        match = pattern.search(text)
        if match:
            value = match.group(1)
            if value and value not in _WH_STOPS:
                prefs["পেশা"] = value.strip()
            break

    for pattern in _INTEREST_RES:
        match = pattern.search(text)
        if match:
            value = match.group(1)
            if value and value not in _WH_STOPS:
                prefs["পছন্দ"] = value.strip()
            break

    return prefs


async def save_preferences(
    session: AsyncSession, user_id: object, prefs: dict[str, str], source_text: str | None = None
) -> None:
    """Upsert ``{key: value}``; empty value deletes the key; records provenance."""
    for key, value in prefs.items():
        row = await session.scalar(
            select(UserPreference).where(
                UserPreference.user_id == user_id, UserPreference.key == key
            )
        )
        if value == "":
            if row is not None:
                await session.delete(row)
            continue
        if row is None:
            session.add(
                UserPreference(
                    user_id=user_id, key=key, value=value, source_text=source_text, confidence=1.0
                )
            )
        elif row.value != value:
            row.value = value
            row.source_text = source_text
            row.confidence = 1.0


async def load_preferences(session: AsyncSession, user_id: object) -> dict[str, str]:
    rows = (
        await session.execute(
            select(UserPreference.key, UserPreference.value).where(
                UserPreference.user_id == user_id
            )
        )
    ).all()
    return {key: value for key, value in rows}


def format_preferences(prefs: dict[str, str]) -> str:
    joined = ", ".join(f"{key}={value}" for key, value in prefs.items())
    return f"User info: {joined}"


# ── deterministic recall ────────────────────────────────────────────────────

_NAME_QUERY = re.compile(r"আমার\s+নাম\s*কী|আমি\s+কে|what is my name|what's my name", re.I)
_LOCATION_QUERY = re.compile(
    r"আমি\s+কোথায়\s+থাকি|আমার\s+(?:বাসা|বাড়ি)\s+কোথায়|where do i live|where am i", re.I
)
_PROFILE_QUERY = re.compile(
    r"আমার\s+সম্পর্কে\s+তুমি|তুমি\s+আমার\s+ব্যাপারে|তোমার\s+আমার\s+কথা|what do you know about me"
)
_RECENT_QUERY = re.compile(
    r"আমি\s+(?:\d+\s*(?:মিনিট|সেকেন্ড|ঘণ্টা|ঘণ্টা|দিন)\s*আগে|একটু\s+আগে|সর্বশেষ)\s*কী\s+বল|"
    r"আগের\s+মেসেজে\s+কী",
    re.I,
)


def detect_memory_query(text: str) -> str | None:
    name_hit = bool(_NAME_QUERY.search(text))
    location_hit = bool(_LOCATION_QUERY.search(text))
    if name_hit and location_hit:
        return "profile"  # "আমার নাম কী এবং আমি কোথায় থাকি?" → answer everything
    if name_hit:
        return "name"
    if location_hit:
        return "location"
    if _PROFILE_QUERY.search(text):
        return "profile"
    if _RECENT_QUERY.search(text):
        return "recent"
    return None


def _relative_time(created_at: datetime | None) -> str:
    if created_at is None:
        return "কিছুক্ষণ আগে"
    delta = datetime.now().replace(tzinfo=None) - created_at.replace(tzinfo=None)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return f"{max(int(delta.total_seconds()), 1)} সেকেন্ড আগে"
    if minutes < 60:
        return f"{minutes} মিনিট আগে"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ঘণ্টা আগে"
    return f"{hours // 24} দিন আগে"


async def answer_memory_query(
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    category: str,
) -> str | None:
    """Deterministic ground-truth answer (None when no memory exists)."""
    if category == "recent":
        rows = (
            await session.execute(
                select(Message.direction, Message.text, Message.created_at)
                .where(Message.conversation_id == conversation_id, Message.direction == "in")
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(5)
            )
        ).all()
        if not rows:
            return "আপনি এখনো কিছু লেখেননি, তাই আগের কথা মনে নেই।"
        lines = [f"- ({_relative_time(created)}): {text}" for _, text, created in rows]
        return "আপনি সম্প্রতি যা বলেছিলেন:\n" + "\n".join(lines)

    prefs = await load_preferences(session, user_id)
    if category == "name":
        return f"আপনার নাম {prefs['নাম']}।" if prefs.get("নাম") else None
    if category == "location":
        return f"আপনি {prefs['শহর']} থাকেন।" if prefs.get("শহর") else None
    if category == "profile":
        if not prefs:
            return None
        joined = ", ".join(f"{k}={v}" for k, v in prefs.items())
        return f"আপনার সম্পর্কে যা মনে রেখেছি: {joined}।"
    return None


# ── hybrid RAG (episodic chunks) ─────────────────────────────────────────────

_STOP_TOKENS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "is",
    "are",
    "আমি",
    "আমার",
    "আপনি",
    "তুমি",
    "এবং",
    "কী",
    "কি",
    "হল",
    "হয়",
    "একটি",
    "ছিল",
}


def tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z0-9]+|[\u0980-\u09FF]+", text.lower())
    return [t for t in tokens if t not in _STOP_TOKENS and len(t) > 1]


def make_keywords(text: str) -> str:
    return " ".join(sorted(set(tokenize(text)))[:40])


def keyword_score(query_tokens: list[str], keywords: str | None) -> float:
    if not keywords or not query_tokens:
        return 0.0
    stored = set(keywords.split())
    hits = sum(1 for t in query_tokens if t in stored)
    return hits / max(len(query_tokens), 1)


async def add_memory_chunk(
    session: AsyncSession,
    user_id: object,
    content: str,
    chunk_type: str = "conversation",
) -> None:
    session.add(
        MemoryChunk(
            user_id=user_id,
            chunk_type=chunk_type,
            content=content.strip(),
            keywords=make_keywords(content),
        )
    )


async def retrieve_chunks(
    session: AsyncSession, user_id: object, query: str, limit: int = 3
) -> list[str]:
    query_tokens = tokenize(query)
    if not query_tokens:
        return []
    rows = (
        await session.execute(
            select(MemoryChunk.content, MemoryChunk.keywords, MemoryChunk.created_at)
            .where(MemoryChunk.user_id == user_id)
            .order_by(MemoryChunk.created_at.desc())
            .limit(200)
        )
    ).all()
    scored = sorted(
        ((keyword_score(query_tokens, kw), content) for content, kw, _ in rows),
        key=lambda pair: pair[0],
        reverse=True,
    )
    return [content for score, content in scored if score > 0][:limit]


async def prune_messages(
    session: AsyncSession,
    conversation_id: object,
    *,
    keep: int = 20,
    before: datetime | None = None,
) -> int:
    """Delete all but the most recent ``keep`` messages of a conversation."""
    if keep < 1:
        return 0
    rows = (
        await session.execute(
            select(Message.id, Message.direction, Message.text, Message.created_at)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
        )
    ).all()
    if len(rows) <= keep:
        return 0
    recent_ids = {row[0] for row in rows[:keep]}
    stmt = delete(Message).where(
        Message.conversation_id == conversation_id,
        Message.id.notin_(list(recent_ids)),
    )
    if before is not None:
        stmt = stmt.where(Message.created_at < before)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def summarize_old_turns(
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    *,
    recent_keep: int = 20,
) -> str | None:
    """Compress the turns beyond the recent window into one episodic chunk.

    Returns the summary when a chunk was written, else None. No LLM is needed:
    a deterministic concatenation of the pruned turns is used (the chat brain
    remains available for higher-quality summaries later).
    """
    rows = (
        await session.execute(
            select(Message.direction, Message.text, Message.created_at)
            .where(
                Message.conversation_id == conversation_id,
                Message.direction.in_(["in", "out"]),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(recent_keep + 50)
        )
    ).all()
    older = [(direction, text) for direction, text, _ in rows[recent_keep:]]
    if not older:
        return None
    older.reverse()
    lines = [f"{'[User]' if d == 'in' else '[Bot]'}: {t}" for d, t in older if t]
    content = "সংক্ষিপ্ত অতীত কথোপকথন:\n" + "\n".join(lines[-40:])
    await add_memory_chunk(session, user_id, content, chunk_type="conversation")
    return content
