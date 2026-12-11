"""Outbox dispatcher: retry/backoff/dead-letter and dedupe behaviour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from core.db.models import Conversation, Message, Outbox, User
from core.gateway.outbox import dispatch_outbox


async def _add_outbox(deps, text: str = "hi") -> None:
    async with deps.session_factory() as session:
        user = User(display_name="o", role="owner")
        session.add(user)
        await session.flush()
        conversation = Conversation(channel="telegram", chat_id="1", user_id=user.id)
        session.add(conversation)
        await session.flush()
        outbound = Message(
            conversation_id=conversation.id, direction="out", role="assistant", text=text
        )
        session.add(outbound)
        await session.flush()
        session.add(
            Outbox(
                channel="telegram",
                chat_id="1",
                payload={"text": text, "_message_id": outbound.id},
                status="pending",
            )
        )
        await session.commit()


async def _past() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)


async def test_outbox_429_then_200_sends_once(fake_deps, mock) -> None:
    deps = fake_deps
    await _add_outbox(deps)

    mock.override("sendMessage", httpx.Response(429, json={"ok": False, "description": "slow"}))
    sent = await dispatch_outbox(deps)
    assert sent == 0

    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.attempts == 1
        assert row.status == "pending"

    mock._overrides.pop("sendMessage", None)
    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        row.next_try_at = await _past()
        await session.commit()

    sent = await dispatch_outbox(deps)
    assert sent == 1
    assert len(mock.sent) == 1

    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.status == "sent"

    count = await dispatch_outbox(deps)
    assert count == 0  # already sent → deduped


async def test_outbox_403_dead_immediately(fake_deps, mock) -> None:
    deps = fake_deps
    await _add_outbox(deps)
    mock.override("sendMessage", httpx.Response(403, json={"ok": False, "description": "blocked"}))

    sent = await dispatch_outbox(deps)

    assert sent == 0
    assert len(mock.sent) == 0
    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.status == "dead"


async def test_outbox_stores_message_id_on_send(fake_deps, mock) -> None:
    deps = fake_deps
    await _add_outbox(deps)
    await dispatch_outbox(deps)

    async with deps.session_factory() as session:
        message = await session.scalar(select(Message).where(Message.direction == "out"))
    assert message is not None
    assert message.channel_message_id == "1001"
