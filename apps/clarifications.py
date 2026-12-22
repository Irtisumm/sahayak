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
# Owner requirements and answers are preserved verbatim (2026-12-22): the
# earlier 500-char intent / 2000-char answer slicing silently dropped the
# deliverables section of a long request after clarification.
MAX_INTENT_CHARS = 8000
MAX_QUESTION_CHARS = 900
MAX_ANSWERS_CHARS = 8000
_MARKER = re.compile(r"\[CLARIFY\]\s*(.+)$", re.MULTILINE)
_NUMBERED = re.compile(r"(?:^|\n)\s*(?:[১-৯1-9][\.\)\:]|[(\s]*[১-৯1-9][)\.])\s*", re.MULTILINE)
# Unicode-aware word characters: Latin, digits, underscore and the Bengali
# block (letters + combining vowel signs/marks). Used so short Bengali phrases
# match as whole words, never as substrings of unrelated words (না in তুলনা,
# থাক in থাকবে).
_WORD_CHARS = r"A-Za-z0-9_\u0980-\u09FF"
_CANCEL_WORDS = (
    "cancel",
    "nevermind",
    "never mind",
    "forget it",
    "বাতিল",
    "বাতিল করো",
    "থাক",
    "থাক না",
    "দরকার নেই",
    "শেষ করো",
)
_NEW_TASK_MARKERS = (
    "new task",
    "another task",
    "different task",
    "new request",
    "নতুন কাজ",
    "আরেকটা কাজ",
    "আরেকটি কাজ",
    "অন্য একটা কাজ",
    "অন্য কাজ",
    "নতুন অনুরোধ",
    "এখন অন্য",
)
_CORRECTION_MARKERS = (
    "actually",
    "instead",
    "correction",
    "i meant",
    "আসলে",
    "বরং",
    "সংশোধন",
    "ভুল করে",
    "এটা নয়",
    "ওটা নয়",
)
_SMALLTALK = (
    "hi",
    "hello",
    "hey",
    "thanks",
    "thank you",
    "ok thanks",
    "how are you",
    "হাই",
    "হ্যালো",
    "ধন্যবাদ",
    "কেমন আছো",
    "কেমন আছেন",
    "ভালো থেকো",
)
_TASK_VERBS = (
    "করো",
    "তৈরি করো",
    "বানাও",
    "লিখে দাও",
    "লিখো",
    "গবেষণা করো",
    "create",
    "build",
    "make",
    "write",
    "generate",
    "research",
    "prepare",
    "fix",
    "analyze",
    "analyse",
)


def contains_phrase(text: str, phrase: str) -> bool:
    """Whole-word phrase match for ASCII and Bengali text."""

    if not phrase:
        return False
    if phrase.isascii():
        return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None
    pattern = rf"(?<![{_WORD_CHARS}]){re.escape(phrase)}(?![{_WORD_CHARS}])"
    return re.search(pattern, text) is not None


def contains_any(text: str, phrases: tuple[str, ...]) -> bool:
    return any(contains_phrase(text, phrase) for phrase in phrases)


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
    intent = match.group(1).strip()[:MAX_INTENT_CHARS]
    without = (reply[: match.start()]).rstrip()
    if not intent:
        return without, None
    return without, intent


def extract_questions(reply: str) -> tuple[str, ...]:
    """Pull the numbered clarifying questions out of a reply (bounded)."""

    parts = [part.strip() for part in _NUMBERED.split(reply) if part and part.strip()]
    questions = tuple(
        " ".join(part.split())[:MAX_QUESTION_CHARS]
        for part in parts
        if ("?" in part or "？" in part or "নাকি" in part or "লিখুন" in part)
    )
    return questions[:MAX_QUESTIONS]


def compose_resumed_prompt(
    intent: str, questions: tuple[str, ...], answers_text: str, *, correction: bool = False
) -> str:
    """Build the task prompt that resumes the original request with answers."""

    lines = [(intent.strip() or "(অস্পষ্ট কাজ)")[:MAX_INTENT_CHARS]]
    if questions:
        lines.append("")
        lines.append("The owner answered the clarifying questions:")
        lines.append(f"Questions: {' | '.join(questions)}")
    lines.append(f"Owner's answers: {answers_text.strip()[:MAX_ANSWERS_CHARS]}")
    if correction:
        lines.append(
            "Note: the owner's reply is a correction/clarification of an earlier answer; "
            "apply it as the final instruction."
        )
    lines.append("Proceed with the task using these answers; do not ask the same questions again.")
    return "\n".join(lines)


async def save_pending(
    deps: Deps, chat_id: str, intent: str, questions: tuple[str, ...]
) -> PendingClarification:
    now = time.time()
    record = PendingClarification(
        intent=intent.strip()[:MAX_INTENT_CHARS],
        questions=tuple(question[:MAX_QUESTION_CHARS] for question in questions[:MAX_QUESTIONS]),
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
    return contains_any(lowered, _CANCEL_WORDS)


def _overlaps_pending(text: str, pending: PendingClarification) -> bool:
    """True when the message shares a meaningful token with the pending task."""

    pending_text = f"{pending.intent} {' '.join(pending.questions)}".casefold()
    pending_tokens = {
        tok for tok in re.findall(rf"[{_WORD_CHARS}]+", pending_text) if len(tok) >= 3
    }
    message_tokens = {tok for tok in re.findall(rf"[{_WORD_CHARS}]+", text) if len(tok) >= 3}
    return bool(pending_tokens & message_tokens)


def classify_reply(text: str, pending: PendingClarification) -> str:
    """Classify an owner message received while a clarification is pending.

    Returns one of: ``answer``, ``cancel``, ``correction``, ``new_task``,
    ``unrelated``. Conservative by design: an ambiguous short reply is an
    answer; only explicit markers or a long unrelated imperative request move
    the conversation elsewhere.
    """

    cleaned = (text or "").strip()
    if not cleaned:
        return "unrelated"
    lowered = cleaned.casefold()
    if is_cancel(lowered):
        return "cancel"
    if contains_any(lowered, _NEW_TASK_MARKERS):
        return "new_task"
    if contains_any(lowered, _CORRECTION_MARKERS):
        return "correction"
    if len(cleaned) <= 32 and contains_any(lowered, _SMALLTALK):
        return "unrelated"
    if (
        len(cleaned) >= 80
        and contains_any(lowered, _TASK_VERBS)
        and not _overlaps_pending(lowered, pending)
    ):
        return "new_task"
    return "answer"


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
