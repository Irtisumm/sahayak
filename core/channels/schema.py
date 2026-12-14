"""Unified message contract (PROJECT_PLAN.md 3.4) as Pydantic v2 models.

This is the only message shape the agent brain may see. Nothing under
``core/agent`` or ``apps/worker`` may import Telegram-specific code — only this
schema.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

MessageType = Literal["text", "command", "callback", "photo", "document", "voice", "unsupported"]


class Sender(BaseModel):
    channel_user_id: str
    display_name: str | None = None


class Attachment(BaseModel):
    kind: str
    file_id: str
    mime_type: str | None = None
    size: int | None = None
    caption: str | None = None


class Button(BaseModel):
    text: str
    callback_data: str


class UnifiedMessage(BaseModel):
    id: str
    channel: str
    channel_message_id: str
    chat_id: str
    sender: Sender
    type: MessageType = "text"
    text: str | None = None
    attachments: list[Attachment] = Field(default_factory=list)
    reply_to: str | None = None
    command: str | None = None
    command_args: list[str] = Field(default_factory=list)
    callback_data: str | None = None
    received_at: datetime
    raw: dict[str, Any] = Field(default_factory=dict)


class OutgoingMessage(BaseModel):
    text: str
    parse_mode: str | None = None
    buttons: list[list[Button]] | None = None
    reply_to: str | None = None


class OutgoingDocument(BaseModel):
    """A local file queued for document delivery through a channel adapter."""

    type: Literal["document"] = "document"
    path: Path
    caption: str | None = None

    @field_validator("path")
    @classmethod
    def _require_absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("document path must be absolute")
        return value


def parse_command(text: str) -> tuple[str, list[str]]:
    """Parse ``/model@MyBot local`` → (``"model"``, ``["local"]``).

    The ``@bot_name`` suffix is stripped; everything else is whitespace-split.
    """
    body = text[1:].split(maxsplit=1)
    command = body[0].split("@", 1)[0].lower() if body else ""
    args = body[1].split() if len(body) > 1 else []
    return command, args
