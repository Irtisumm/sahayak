"""Outbox duplicate-dispatch regression tests (LITE MODE double-send bug).

These pin the fix for two dispatchers racing on the same ``pending`` outbox row
(``apps/run_lite.py`` runs ``dispatcher_loop`` every 1s *and* ``process_event``
enqueues ``dispatch_outbox`` onto the InlineQueue). SQLite has no
``FOR UPDATE SKIP LOCKED``, so a plain SELECT-then-send lets both dispatchers
see the row as ``pending`` and each send it before either marks it ``sent``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from core.db.models import Conversation, Message, Outbox, User
from core.gateway.outbox import dispatch_outbox


async def _seed_pending_outbox(deps, text: str = "hi") -> int:
    """Create User → Conversation → outbound Message → pending Outbox row."""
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
        row = Outbox(
            channel="telegram",
            chat_id="1",
            payload={"text": text, "_message_id": outbound.id},
            status="pending",
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return row.id


def _past() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)


async def test_two_dispatchers_send_exactly_once(fake_deps, mock) -> None:
    deps = fake_deps
    outbox_id = await _seed_pending_outbox(deps)

    await asyncio.gather(dispatch_outbox(deps), dispatch_outbox(deps))

    assert len(mock.sent) == 1

    async with deps.session_factory() as session:
        row = await session.get(Outbox, outbox_id)
        assert row.status == "sent"


async def test_recovers_expired_sending_row(fake_deps, mock) -> None:
    deps = fake_deps
    outbox_id = await _seed_pending_outbox(deps)

    async with deps.session_factory() as session:
        await session.execute(
            update(Outbox)
            .where(Outbox.id == outbox_id)
            .values(status="sending", locked_until=_past())
        )
        await session.commit()

    sent = await dispatch_outbox(deps)
    assert sent == 1
    assert len(mock.sent) == 1

    async with deps.session_factory() as session:
        row = await session.get(Outbox, outbox_id)
        assert row.status == "sent"
