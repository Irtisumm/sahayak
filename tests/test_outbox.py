"""Outbox dispatcher: retry/backoff/dead-letter and dedupe behaviour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select
from structlog.testing import capture_logs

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


async def _add_payload(deps, payload: dict, dedupe_key: str) -> None:
    async with deps.session_factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id="1",
                payload=payload,
                dedupe_key=dedupe_key,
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


async def test_outbox_text_path_still_uses_send_message(fake_deps, mock) -> None:
    await _add_outbox(fake_deps, "unchanged text")

    sent = await dispatch_outbox(fake_deps)

    assert sent == 1
    assert [item["text"] for item in mock.sent] == ["unchanged text"]
    assert mock.sent_documents == []


async def test_outbox_document_uses_send_document_multipart(
    fake_deps, mock, tmp_path: Path
) -> None:
    path = tmp_path / "portfolio.zip"
    content = b"mock portfolio archive"
    path.write_bytes(content)
    await _add_payload(
        fake_deps,
        {
            "type": "document",
            "path": str(path.resolve()),
            "caption": "Your portfolio website",
        },
        "document:portfolio",
    )

    sent = await dispatch_outbox(fake_deps)

    assert sent == 1
    assert mock.sent == []
    assert len(mock.sent_documents) == 1
    request = mock.sent_documents[0]
    assert request["content_type"].startswith("multipart/form-data; boundary=")
    body = request["body"]
    assert b'name="chat_id"' in body
    assert b'name="caption"' in body
    assert b"Your portfolio website" in body
    assert b'name="document"; filename="portfolio.zip"' in body
    assert content in body
    async with fake_deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row is not None
        assert row.status == "sent"


async def test_missing_document_logs_error_and_send_loop_survives(
    fake_deps, mock, tmp_path: Path
) -> None:
    missing = tmp_path / "does-not-exist.pdf"
    await _add_payload(
        fake_deps,
        {"type": "document", "path": str(missing.resolve()), "caption": "Missing"},
        "document:missing",
    )
    await _add_payload(fake_deps, {"text": "later text still sends"}, "text:after-missing")

    with capture_logs() as logs:
        sent = await dispatch_outbox(fake_deps)

    assert sent == 1
    assert [item["text"] for item in mock.sent] == ["later text still sends"]
    assert mock.sent_documents == []
    async with fake_deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
    assert rows[0].status == "pending"
    assert rows[0].attempts == 1
    assert rows[1].status == "sent"
    errors = [entry for entry in logs if entry.get("event") == "outbox.error"]
    assert any("does-not-exist.pdf" in str(entry.get("error", "")) for entry in errors)
