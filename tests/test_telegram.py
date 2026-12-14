"""Telegram adapter tests: parsing, command parsing, message splitting, errors."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from apps import deliver_artifact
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
    assert mock.sent_documents == []


async def test_send_document_uses_multipart_document_field(mock, tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    content = b"%PDF-1.4\nmock report\n%%EOF"
    path.write_bytes(content)

    message_id = await mock.adapter.send_document("12345", path, caption="Quarterly report")

    assert message_id.isdigit()
    assert mock.sent == []
    assert len(mock.sent_documents) == 1
    request = mock.sent_documents[0]
    assert request["content_type"].startswith("multipart/form-data; boundary=")
    body = request["body"]
    assert b'name="chat_id"' in body
    assert b"\r\n\r\n12345\r\n" in body
    assert b'name="caption"' in body
    assert b"\r\n\r\nQuarterly report\r\n" in body
    assert b'name="document"; filename="report.pdf"' in body
    assert b"Content-Type: application/pdf" in body
    assert content in body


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


def test_deliver_artifact_cli_reads_dotenv_without_printing_credentials(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    token = "cli-secret-token"
    chat_id = "cli-secret-chat-id"
    env_file = tmp_path / "production.env"
    env_file.write_text(
        f"TELEGRAM_BOT_TOKEN={token}\nOWNER_TELEGRAM_ID={chat_id}\n",
        encoding="utf-8",
    )
    path = tmp_path / "artifact.pdf"
    path.write_bytes(b"mock artifact")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)
    calls: dict[str, object] = {}

    class FakeAdapter:
        def __init__(self, received_token: str, api_base: str) -> None:
            calls["token"] = received_token
            calls["api_base"] = api_base

        async def send_document(
            self, received_chat_id: str, received_path: Path, *, caption: str | None = None
        ) -> str:
            calls["chat_id"] = received_chat_id
            calls["path"] = received_path
            calls["caption"] = caption
            return "2001"

        async def aclose(self) -> None:
            calls["closed"] = True

    monkeypatch.setattr(deliver_artifact, "TelegramAdapter", FakeAdapter)

    exit_code = deliver_artifact.main([str(path), "--caption", "Demo", "--env-file", str(env_file)])

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert exit_code == 0
    assert token not in output
    assert chat_id not in output
    assert f"present (length {len(token)})" in output
    assert f"present (length {len(chat_id)})" in output
    assert calls == {
        "token": token,
        "api_base": "https://api.telegram.org",
        "chat_id": chat_id,
        "path": path.resolve(),
        "caption": "Demo",
        "closed": True,
    }
