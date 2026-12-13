"""Short-term conversation memory (PROJECT_PLAN.md 4.4.9, Step 2 B6).

Loads the last N user/assistant messages of a conversation after any
``context_reset_at``, trimmed to an approximate token budget (chars/4).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Message


async def load_recent(
    session: AsyncSession,
    conversation_id: object,
    *,
    limit: int = 20,
    context_reset_at: datetime | None = None,
    max_chars: int = 24_000,  # ≈ 6000 tokens at 4 chars/token
    include_created: bool = False,
) -> list[dict[str, Any]]:
    stmt = (
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.direction.in_(["in", "out"]),
            Message.role.in_(["user", "assistant"]),
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    if context_reset_at is not None:
        stmt = stmt.where(Message.created_at > context_reset_at)

    rows = list((await session.execute(stmt)).scalars().all())
    rows.reverse()  # oldest first

    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "role": "assistant" if row.role == "assistant" else "user",
            "content": row.text or "",
        }
        if include_created:
            item["created_at"] = row.created_at
        items.append(item)

    total = sum(len(str(item["content"])) for item in items)
    while items and total > max_chars:
        removed = items.pop(0)
        total -= len(str(removed["content"]))
    return items


def build_chat_messages(recent: list[dict[str, str]], system_prompt: str) -> list[dict[str, Any]]:
    """Assemble a LiteLLM-style messages list from a system prompt + history."""
    return [{"role": "system", "content": system_prompt}, *recent]
