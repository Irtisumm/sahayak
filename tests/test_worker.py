"""Worker handlers: process_event routing, commands, short-term memory, LLM fallback."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from itertools import count

from sqlalchemy import func, select

from apps.worker import handlers
from core.db.models import Conversation, Event, Message, Outbox, Setting, User
from core.memory.short_term import load_recent
from core.models.llm_router import LLMClient
from tests.conftest import SpyingQueue, bootstrap_owner


def _owner_message(text: str) -> dict:
    message_id = next(_message_id)
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": 1700000000,
            "text": text,
        },
    }


_message_id = count(1)


async def _outbox_text(deps) -> str:
    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox).order_by(Outbox.id.desc()))
        return "" if row is None else (row.payload or {}).get("text", "")


async def _ingest_and_process(deps, text: str) -> None:
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)
    await deps.gateway.ingest("telegram", _owner_message(text))
    event_id = spy.enqueued[0][1]["event_id"]
    await handlers.process_event(deps, event_id=event_id)


async def test_process_event_text_replies_with_fake(fake_deps) -> None:
    deps = fake_deps
    await _ingest_and_process(deps, "হ্যালো")

    reply = await _outbox_text(deps)
    assert "[fake]" in reply
    assert "হ্যালো" in reply

    async with deps.session_factory() as session:
        events = await session.scalar(select(Event))
        messages = (await session.execute(select(Message))).scalars().all()
    assert events is not None
    assert {m.direction for m in messages} == {"in", "out"}


async def test_process_event_is_idempotent(fake_deps) -> None:
    deps = fake_deps
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)
    await deps.gateway.ingest("telegram", _owner_message("হ্যালো"))
    event_id = spy.enqueued[0][1]["event_id"]

    await handlers.process_event(deps, event_id=event_id)
    await handlers.process_event(deps, event_id=event_id)

    async with deps.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Outbox))
    assert count == 1


COMMANDS = [
    ("/start", "স্বাগতম"),
    ("/help", "/help"),
    ("/status", "সহায়ক v"),
    ("/reset", "নতুন করে"),
    ("/blah", "এই কমান্ডটি চিনি না"),
]


async def test_commands_reply_in_bengali(fake_deps) -> None:
    for command, expected in COMMANDS:
        deps = fake_deps
        await _ingest_and_process(deps, command)
        assert expected in await _outbox_text(deps), command


async def test_model_command_persists(fake_deps) -> None:
    deps = fake_deps
    await _ingest_and_process(deps, "/model cloud")
    async with deps.session_factory() as session:
        row = await session.get(Setting, "llm.mode")
    assert row is not None
    assert row.value == "cloud"


async def test_short_term_memory_limit_and_reset(fake_deps) -> None:
    deps = fake_deps
    async with deps.session_factory() as session:
        user = User(display_name="o", role="owner")
        session.add(user)
        await session.flush()
        conversation = Conversation(channel="telegram", chat_id="1", user_id=user.id)
        session.add(conversation)
        await session.flush()
        base = datetime.now(UTC).replace(tzinfo=None)
        for i in range(5):
            session.add(
                Message(
                    conversation_id=conversation.id,
                    direction="in" if i % 2 == 0 else "out",
                    role="user" if i % 2 == 0 else "assistant",
                    text=f"m{i}",
                    created_at=base + timedelta(seconds=i),
                )
            )
        await session.commit()

        recent = await load_recent(session, conversation.id, limit=3)
        assert [m["content"] for m in recent] == ["m2", "m3", "m4"]

        reset_at = base + timedelta(seconds=2.5)
        recent_after = await load_recent(
            session, conversation.id, limit=10, context_reset_at=reset_at
        )
        assert [m["content"] for m in recent_after] == ["m3", "m4"]


async def test_llm_falls_back_to_fake_when_local_unavailable(settings) -> None:
    overridden = settings.model_copy(
        update={"llm_mode": "auto", "llm_model_cloud": None, "openrouter_api_key": ""}
    )
    client = LLMClient(overridden)

    async def _false() -> bool:
        return False

    # Deterministic: force the "local unavailable" branch without touching the
    # network, so this never attempts a real (slow) Ollama model load.
    client._local_available = _false  # type: ignore[method-assign]

    result = await client.complete("fast", [{"role": "user", "content": "হ্যালো"}])
    assert result.model == "fake"
    assert "[fake]" in result.text


async def test_process_event_rejects_non_uuid(fake_deps) -> None:
    # Must not raise on an invalid id.
    await handlers.process_event(fake_deps, event_id="not-a-uuid")
    await handlers.process_event(fake_deps, event_id=str(uuid.uuid4()))
