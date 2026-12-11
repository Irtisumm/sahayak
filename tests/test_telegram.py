"""Telegram adapter tests: parsing, command parsing, message splitting, errors."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from core.channels.schema import OutgoingMessage, parse_command
from core.channels.telegram import TelegramAPIError, split_text

FIXTURES = Path(__file__).parent / "fixtures" / "telegram"


def _load(name: str) -> dict:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


@pytest.mark.parametrize(
    "name,expected_type,attrs",
    [
        ("text.json", "text", {"text": "হ্যালো", "sender_channel_user_id": "12345"}),
        ("command.json", "command", {"command": "status", "command_args": []}),
        ("command_with_botname.json", "command", {"command": "model", "command_args": ["local"]}),
        ("callback.json", "callback", {"callback_data": "approve:1"}),
        ("document.json", "document", {}),
        ("voice.json", "voice", {}),
        ("sticker.json", "unsupported", {}),
    ],
)
async def test_parse_fixtures(mock, name, expected_type, attrs) -> None:
    unified = await mock.adapter.parse(_load(name))
    assert unified is not None
    assert unified.type == expected_type
    for key, value in attrs.items():
        target = unified.sender if key == "sender_channel_user_id" else unified
        attr = "channel_user_id" if key == "sender_channel_user_id" else key
        assert getattr(target, attr) == value


async def test_parse_photo_attachment(mock) -> None:
    unified = await mock.adapter.parse(_load("photo.json"))
    assert unified is not None
    assert unified.type == "photo"
    assert len(unified.attachments) == 1
    assert unified.attachments[0].kind == "photo"
    assert unified.attachments[0].file_id == "big"


async def test_parse_edited_message_ignored(mock) -> None:
    assert await mock.adapter.parse(_load("edited_message.json")) is None


def test_parse_command_strips_botname() -> None:
    assert parse_command("/model@SahayakBot local") == ("model", ["local"])
    assert parse_command("/start") == ("start", [])


def test_split_text_keeps_every_char() -> None:
    unit = "বাংলা টেক্সট "
    text = unit * 1000
    chunks = split_text(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert "".join(chunks) == text


async def test_send_splits_long_messages(mock) -> None:
    await mock.adapter.send("1", OutgoingMessage(text="বাংলা টেক্সট " * 1000))
    assert len(mock.sent) > 1
    assert all(len(m["text"]) <= 4096 for m in mock.sent)


async def test_send_returns_message_id(mock) -> None:
    message_id = await mock.adapter.send("1", OutgoingMessage(text="hi"))
    assert message_id.isdigit()


async def test_429_is_retryable_with_retry_after(mock) -> None:
    mock.override(
        "sendMessage",
        httpx.Response(
            429, json={"ok": False, "description": "slow down", "parameters": {"retry_after": 5}}
        ),
    )
    with pytest.raises(TelegramAPIError) as excinfo:
        await mock.adapter.send("1", OutgoingMessage(text="x"))
    assert excinfo.value.retryable is True
    assert excinfo.value.retry_after == 5


async def test_403_is_non_retryable(mock) -> None:
    mock.override("sendMessage", httpx.Response(403, json={"ok": False, "description": "blocked"}))
    with pytest.raises(TelegramAPIError) as excinfo:
        await mock.adapter.send("1", OutgoingMessage(text="x"))
    assert excinfo.value.retryable is False
    from tests.conftest import TOKEN

    assert TOKEN not in str(excinfo.value)
