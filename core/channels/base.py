"""Channel adapter contract.

``UnifiedMessage`` (PROJECT_PLAN.md 3.4) is the only message shape the agent
brain may ever read; ``ChannelAdapter`` (4.4.1) is implemented once per platform.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class Sender(BaseModel):
    channel_user_id: str
    display_name: str | None = None


class UnifiedMessage(BaseModel):
    """Normalized incoming message shared by every channel adapter."""

    id: str
    channel: str
    channel_message_id: str
    chat_id: str
    sender: Sender
    type: str = "text"
    text: str | None = None
    attachments: list[Any] = Field(default_factory=list)
    reply_to: str | None = None
    command: str | None = None
    callback_data: str | None = None
    received_at: datetime
    raw: dict[str, Any] = Field(default_factory=dict)


class OutgoingMessage(BaseModel):
    text: str
    reply_to: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)  # keyboards, buttons, …


class ChannelAdapter(ABC):
    name: str

    @abstractmethod
    async def verify(self, request: Any) -> bool:
        """Verify webhook signature / secret token."""

    @abstractmethod
    async def parse(self, payload: dict[str, Any]) -> UnifiedMessage:
        """Convert a raw platform payload into a ``UnifiedMessage``."""

    @abstractmethod
    async def send(self, chat_id: str, reply: OutgoingMessage) -> str:
        """Send a message; return the platform message id."""

    @abstractmethod
    async def edit(self, chat_id: str, message_id: str, reply: OutgoingMessage) -> None:
        """Edit a previously sent message (progress updates)."""

    async def send_approval(self, chat_id: str, text: str, approval_id: str) -> str:
        """Send an approval prompt with inline/interactive controls."""
        return await self.send(
            chat_id, OutgoingMessage(text=text, extra={"approval_id": approval_id})
        )
