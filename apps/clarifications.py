"""Durable pending-clarification state for substantial owner tasks.

When Sahayak asks the owner 3-4 clarifying questions before starting a big
task, the pending state must survive restarts and the owner's next natural
reply must resume the original intent automatically — without slash commands.

Storage uses the existing ``settings`` table (key → JSON), so no schema
migration is involved: one row per owner chat, key
``pending_clarification:<chat_id>``. A pending record expires after 48 hours or
when the owner cancels it.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select

from core.db.models import Setting

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.clarifications")

CLARIFICATION_TTL_SECONDS = 48 * 3600
MAX_QUESTIONS = 4
_MARKER = re.compile(r"\[CLARIFY\]\s*(.+)$", re.MULTILINE)
_NUMBERED = re.compile(r"(?:^|\n)\s*(?:[১-৯1-9][\.\)\:]|[(\s]*[১-৯1-9][)\.])\s*", re.MULTILINE)
_CANCEL_WORDS = (
    "cancel",
    "nevermind",
    "never mind",
    "forget it",
    "বাতিল",
    "থাক",
    "দরকার নেই",
    "শেষ করো",
)


@dataclass(frozen=True)
class PendingClarification:
    intent: str
    questions: tuple[str, ...]
    created_at: float
    expires_at: float


def _key(chat_id: str) -> str:
    return f"pending_clarification:{str(chat_id).strip()[:64]}"


def extract_marker(reply: str) -> tuple[str, str | None]:
    """Split ``[CLARIFY] <intent>`` off a chat reply; return (clean_reply, intent)."""

    match = _MARKER.search(reply)
    if match is None:
        return reply, None
    intent = match.group(1).strip()[:500]
    without = (reply[: match.start()]).rstrip()
    if not intent:
        return without, None
    return without, intent


def extract_questions(reply: str) -> tuple[str, ...]:
    """Pull the numbered clarifying questions out of a reply (bounded)."""

    parts = [part.strip() for part in _NUMBERED.split(reply) if part and part.strip()]
    questions = tuple(
        " ".join(part.split())[:400]
        for part in parts
        if ("?" in part or "？" in part or "নাকি" in part or "লিখুন" in part)
    )
    return questions[:MAX_QUESTIONS]


def compose_resumed_prompt(intent: str, questions: tuple[str, ...], answers_text: str) -> str:
    """Build the task prompt that resumes the original request with answers."""

    lines = [intent.strip() or "(অস্পষ্ট কাজ)"]
    if questions:
        lines.append("")
        lines.append("The owner answered the clarifying questions:")
        lines.append(f"Questions: {' | '.join(questions)}")
    lines.append(f"Owner's answers: {answers_text.strip()[:2000]}")
    lines.append("Proceed with the task using these answers; do not ask the same questions again.")
    return "\n".join(lines)


async def save_pending(
    deps: Deps, chat_id: str, intent: str, questions: tuple[str, ...]
) -> PendingClarification:
    now = time.time()
    record = PendingClarification(
        intent=intent.strip()[:500],
        questions=tuple(question[:400] for question in questions[:MAX_QUESTIONS]),
        created_at=now,
        expires_at=now + CLARIFICATION_TTL_SECONDS,
    )
    payload: dict[str, Any] = {
        "intent": record.intent,
        "questions": list(record.questions),
        "created_at": record.created_at,
        "expires_at": record.expires_at,
    }
    async with deps.session_factory() as session:
        row = await session.get(Setting, _key(chat_id))
        if row is None:
            session.add(Setting(key=_key(chat_id), value=payload))
        else:
            row.value = payload
        await session.commit()
    log.info("clarification.saved", questions=len(record.questions))
    return record


async def load_pending(deps: Deps, chat_id: str) -> PendingClarification | None:
    async with deps.session_factory() as session:
        row = await session.get(Setting, _key(chat_id))
        if row is None:
            return None
        value = row.value if isinstance(row.value, dict) else {}
        expires_at = float(value.get("expires_at") or 0)
        if expires_at <= time.time():
            await session.delete(row)
            await session.commit()
            return None
        questions = tuple(str(q) for q in (value.get("questions") or []))
        return PendingClarification(
            intent=str(value.get("intent") or ""),
            questions=questions,
            created_at=float(value.get("created_at") or 0),
            expires_at=expires_at,
        )


async def clear_pending(deps: Deps, chat_id: str) -> bool:
    async with deps.session_factory() as session:
        rows = (
            (await session.execute(select(Setting).where(Setting.key == _key(chat_id))))
            .scalars()
            .all()
        )
        if not rows:
            return False
        for row in rows:
            await session.delete(row)
        await session.commit()
        return True


def is_cancel(text: str) -> bool:
    lowered = (text or "").strip().casefold()
    return any(word in lowered for word in _CANCEL_WORDS)


async def maybe_capture(deps: Deps, chat_id: str, user_text: str, reply: str) -> str:
    """If the model's reply carries the clarification marker, persist pending state."""

    clean, intent = extract_marker(reply)
    if intent is None:
        return reply
    questions = extract_questions(clean)
    if not questions:
        return clean
    await save_pending(deps, chat_id, user_text, questions)
    return clean
