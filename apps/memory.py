"""Conversation memory + user preferences (Step 4).

Two memory surfaces, both strictly per-user and failure-tolerant (a memory
error must never break a reply):

- **Short history** lives in the existing ``messages`` table (the ``messages``
  rows already store user + bot turns, content and timestamps). ``prune_messages``
  keeps only the last N per conversation.
- **Preferences** live in ``user_prefs``; :func:`extract_preferences` learns
  ``আমার নাম X`` / ``আমি Y-এ থাকি`` from a message and
  :func:`format_preferences` renders them into the system prompt as
  ``User info: নাম=রহিম, শহর=ঢাকা``.
"""

from __future__ import annotations

import re
from datetime import datetime

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Message, UserPreference

log = structlog.get_logger("apps.memory")

# Statement patterns. ``value`` groups are guarded against wh-words/questions
# so ``আমার নাম কী?`` is a recall, not a save.
_NAME_RE = re.compile(r"আমার\s+নাম\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)")
_CITY_RE = re.compile(r"আমি\s+([^\s,।?]+?)(?:তে|য়|এ)\s+থাকি")
_CITY2_RE = re.compile(r"আমার\s+শহর\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)")
_WH_STOPS = {"কী", "কি", "কোথায়", "কোথা", "কাকে", "কেউ", "কোন"}


def extract_preferences(text: str) -> dict[str, str]:
    """Learn preferences from a user statement; ``{}`` for questions/plain chat."""
    if "?" in text:
        return {}
    prefs: dict[str, str] = {}

    name = _NAME_RE.search(text)
    if name and name.group(1) not in _WH_STOPS:
        prefs["নাম"] = name.group(1).strip()

    city = _CITY_RE.search(text) or _CITY2_RE.search(text)
    if city and city.group(1) not in _WH_STOPS:
        prefs["শহর"] = city.group(1).strip()

    return prefs


async def save_preferences(session: AsyncSession, user_id: object, prefs: dict[str, str]) -> None:
    """Upsert ``{key: value}`` for a user (one row per (user, key))."""
    for key, value in prefs.items():
        row = await session.scalar(
            select(UserPreference).where(
                UserPreference.user_id == user_id, UserPreference.key == key
            )
        )
        if row is None:
            session.add(UserPreference(user_id=user_id, key=key, value=value))
        elif row.value != value:
            row.value = value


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
    recent_ids = (
        (
            await session.execute(
                select(Message.id)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(keep)
            )
        )
        .scalars()
        .all()
    )
    if not recent_ids:
        return 0
    stmt = delete(Message).where(
        Message.conversation_id == conversation_id,
        Message.id.notin_(list(recent_ids)),
    )
    if before is not None:
        stmt = stmt.where(Message.created_at < before)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)
