"""Channel adapter contract (PROJECT_PLAN.md 4.4.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from core.channels.schema import OutgoingMessage, UnifiedMessage


class ChannelAdapter(ABC):
    name: str

    @abstractmethod
    async def verify(self, request: Any) -> bool:
        """Verify webhook signature / secret token."""

    @abstractmethod
    async def parse(self, payload: dict[str, Any]) -> UnifiedMessage | None:
        """Convert a raw platform payload into a ``UnifiedMessage`` (or None to ignore)."""

    @abstractmethod
    async def send(self, chat_id: str, reply: OutgoingMessage) -> str:
        """Send a message; return the platform message id."""

    async def send_document(self, chat_id: str, path: Path, *, caption: str | None = None) -> str:
        """Send a local document; return the platform message id when supported."""
        raise NotImplementedError(f"{self.name} does not support document delivery")

    @abstractmethod
    async def edit(self, chat_id: str, message_id: str, reply: OutgoingMessage) -> None:
        """Edit a previously sent message (progress updates)."""

    @abstractmethod
    async def send_typing(self, chat_id: str) -> None:
        """Send a typing indicator."""

    async def send_approval(self, chat_id: str, text: str, approval_id: str) -> str:
        """Send an approval prompt (inline buttons arrive in Step 5)."""
        raise NotImplementedError("approvals are not implemented until Step 5")
