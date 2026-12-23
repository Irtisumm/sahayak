"""Inbound journaling helpers (idempotent events, conversations, messages)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.channels.schema import UnifiedMessage
from core.db.models import Conversation, Event, Message
from core.security.error_sanitizer import redact_chat_credentials, redact_payload


async def insert_event_idempotent(
    session: AsyncSession, channel: str, channel_message_id: str, payload: Any
) -> Event | None:
    """Insert an ``events`` row; return None if it already exists (duplicate)."""
    existing = await session.scalar(
        select(Event).where(
            Event.channel == channel, Event.channel_message_id == channel_message_id
        )
    )
    if existing is not None:
        return None
    event = Event(channel=channel, channel_message_id=channel_message_id, payload=payload)
    session.add(event)
    await session.flush()
    return event


async def upsert_conversation(
    session: AsyncSession, channel: str, chat_id: str, user_id: object
) -> Conversation:
    conversation = await session.scalar(
        select(Conversation).where(Conversation.channel == channel, Conversation.chat_id == chat_id)
    )
    if conversation is None:
        conversation = Conversation(channel=channel, chat_id=chat_id, user_id=user_id)
        session.add(conversation)
        await session.flush()
    conversation.last_message_at = datetime.now(UTC).replace(tzinfo=None)
    return conversation


async def insert_inbound_message(
    session: AsyncSession, conversation: Conversation, msg: UnifiedMessage, event_id: object
) -> Message:
    content = redact_payload(msg.model_dump(mode="json"))
    if not isinstance(content, dict):
        content = {}
    message = Message(
        conversation_id=conversation.id,
        direction="in",
        role="user",
        text=redact_chat_credentials(msg.text),
        content=content,
        event_id=event_id,
        channel_message_id=msg.channel_message_id,
    )
    session.add(message)
    await session.flush()
    return message


async def insert_outbound_message(
    session: AsyncSession, conversation_id: object, text: str, event_id: object
) -> Message:
    message = Message(
        conversation_id=conversation_id,
        direction="out",
        role="assistant",
        text=text,
        content={"text": text},
        event_id=event_id,
    )
    session.add(message)
    await session.flush()
    return message
