"""Telegram adapter (raw httpx — no SDK), PROJECT_PLAN.md 4.4.1 + Step 2 B3.

Token handling: the bot token is used only to build request paths. The full URL
is never logged.
"""

from __future__ import annotations

import asyncio
import mimetypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog

from core.channels.base import ChannelAdapter
from core.channels.schema import (
    Attachment,
    OutgoingMessage,
    Sender,
    UnifiedMessage,
    parse_command,
)

log = structlog.get_logger("core.channels.telegram")

_MAX_MESSAGE_LEN = 4096
# Telegram Bot API sendDocument accepts uploads up to 50 MB per bot.
_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024


class TelegramAPIError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        retry_after: float | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.status_code = status_code


def split_text(text: str, limit: int = _MAX_MESSAGE_LEN) -> list[str]:
    """Split into chunks ≤ ``limit``, breaking only on spaces (no word/grapheme cut).

    Rejoining the returned chunks with ``""`` yields the original string.
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + limit, n)
        if end < n:
            last_space = text.rfind(" ", start, end)
            if last_space > start:
                end = last_space + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _read_document(path: Path) -> tuple[str, bytes, str]:
    """Validate and read one upload off the event loop."""
    if not path.is_absolute():
        raise ValueError("document path must be absolute")
    resolved = path.expanduser().resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("document path is not a file")
    if resolved.stat().st_size > _MAX_DOCUMENT_BYTES:
        raise ValueError("document exceeds Telegram's 50 MB upload limit")
    mime_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    # The 50 MB cap keeps an in-memory multipart body reasonable; no streaming needed.
    return resolved.name, resolved.read_bytes(), mime_type


class TelegramAdapter(ChannelAdapter):
    name = "telegram"

    def __init__(
        self,
        token: str,
        api_base: str = "https://api.telegram.org",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        webhook_secret: str = "",
    ) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._transport = transport
        self._webhook_secret = webhook_secret
        self._client: httpx.AsyncClient | None = None

    @property
    def token(self) -> str:
        return self._token

    def _client_for(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0, transport=self._transport)
        return self._client

    def _path(self, method: str) -> str:
        return f"{self._api_base}/bot{self._token}/{method}"

    # ── ChannelAdapter ─────────────────────────────────────────────────────
    async def verify(self, request: Any) -> bool:
        import hmac

        if not self._webhook_secret:
            return True  # no secret configured → accept (dev)
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        return hmac.compare_digest(header, self._webhook_secret)

    async def parse(self, payload: dict[str, Any]) -> UnifiedMessage | None:
        now = datetime.now(UTC)

        if "callback_query" in payload:
            cq = payload["callback_query"]
            msg = cq.get("message") or {}
            sender = cq.get("from") or {}
            chat = msg.get("chat") or {}
            return UnifiedMessage(
                id=f"cb:{cq.get('id', '')}",
                channel=self.name,
                channel_message_id=f"cb:{cq.get('id', '')}",
                chat_id=str(chat.get("id", "")),
                sender=Sender(
                    channel_user_id=str(sender.get("id", "")),
                    display_name=sender.get("first_name"),
                ),
                type="callback",
                callback_data=cq.get("data"),
                received_at=now,
                raw=payload,
            )

        msg = payload.get("message")
        if msg is None:
            # edited_message / channel_post / service updates are ignored.
            return None

        sender = msg.get("from") or {}
        chat = msg.get("chat") or {}
        sender_id = str(sender.get("id", ""))

        text = msg.get("text")
        attachments: list[Attachment] = []
        msg_type: str = "text"

        if text is not None:
            msg_type = "command" if text.startswith("/") else "text"
        elif msg.get("photo"):
            msg_type = "photo"
            attachments = [_photo_attachment(msg)]
        elif msg.get("document"):
            msg_type = "document"
            attachments = [_doc_attachment(msg)]
        elif msg.get("voice"):
            msg_type = "voice"
            voice = msg["voice"]
            attachments = [
                Attachment(
                    kind="voice",
                    file_id=str(voice.get("file_id", "")),
                    mime_type=voice.get("mime_type"),
                    size=voice.get("file_size"),
                )
            ]
        else:
            msg_type = "unsupported"

        command: str | None = None
        command_args: list[str] = []
        if msg_type == "command" and text:
            command, command_args = parse_command(text)

        return UnifiedMessage(
            id=f"msg:{msg.get('message_id', '')}",
            channel=self.name,
            channel_message_id=str(msg.get("message_id", "")),
            chat_id=str(chat.get("id", "")),
            sender=Sender(channel_user_id=sender_id, display_name=sender.get("first_name")),
            type=msg_type,
            text=text,
            attachments=attachments,
            reply_to=(
                str(msg["reply_to_message"]["message_id"]) if msg.get("reply_to_message") else None
            ),
            command=command,
            command_args=command_args,
            received_at=now,
            raw=payload,
        )

    async def send(self, chat_id: str, reply: OutgoingMessage) -> str:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": reply.text}
        if reply.parse_mode:
            payload["parse_mode"] = reply.parse_mode
        if reply.reply_to:
            payload["reply_to_message_id"] = reply.reply_to
        if reply.buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": b.text, "callback_data": b.callback_data} for b in row]
                    for row in reply.buttons
                ]
            }

        sent_ids: list[str] = []
        for chunk in split_text(reply.text):
            payload["text"] = chunk
            message_id = await self._call("sendMessage", payload)
            sent_ids.append(message_id)
        return sent_ids[0]

    async def send_document(self, chat_id: str, path: Path, *, caption: str | None = None) -> str:
        """Upload one local file with Telegram's multipart ``sendDocument`` API."""
        filename, content, mime_type = await asyncio.to_thread(_read_document, path)
        data = {"chat_id": chat_id}
        if caption is not None:
            data["caption"] = caption
        files = {"document": (filename, content, mime_type)}
        response = await self._client_for().post(self._path("sendDocument"), data=data, files=files)
        body = self._handle("sendDocument", response)
        return str((body.get("result") or {}).get("message_id", ""))

    async def edit(self, chat_id: str, message_id: str, reply: OutgoingMessage) -> None:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": reply.text,
        }
        if reply.parse_mode:
            data["parse_mode"] = reply.parse_mode
        if reply.buttons:
            data["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": b.text, "callback_data": b.callback_data} for b in row]
                    for row in reply.buttons
                ]
            }
        try:
            await self._call("editMessageText", data)
        except TelegramAPIError as exc:
            if exc.retryable is False and "message is not modified" in str(exc):
                return  # treat no-op edit as success
            raise

    async def send_typing(self, chat_id: str) -> None:
        await self._call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    # ── HTTP plumbing ──────────────────────────────────────────────────────
    async def get_me(self) -> dict[str, Any]:
        result = (await self._request("getMe", {}))["result"]
        return result if isinstance(result, dict) else {}

    async def set_webhook(self, url: str, secret_token: str = "") -> None:
        await self._request("setWebhook", {"url": url, "secret_token": secret_token})

    async def delete_webhook(self) -> None:
        await self._request("deleteWebhook", {"drop_pending_updates": False})

    async def get_webhook_info(self) -> dict[str, Any]:
        result = (await self._request("getWebhookInfo", {}))["result"]
        return result if isinstance(result, dict) else {}

    async def get_updates(self, offset: int, long_poll_timeout: int = 30) -> list[dict[str, Any]]:
        body = await self._request(
            "getUpdates",
            {
                "offset": offset,
                "timeout": long_poll_timeout,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=httpx.Timeout(long_poll_timeout + 15.0, connect=10.0),
        )
        return body.get("result") or []

    async def answer_callback(self, callback_query_id: str) -> None:
        await self._request("answerCallbackQuery", {"callback_query_id": callback_query_id})

    async def _request(
        self,
        method: str,
        data: dict[str, Any],
        *,
        timeout: httpx.Timeout | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        client = self._client_for()
        response = await client.post(self._path(method), json=data, timeout=timeout)
        return self._handle(method, response)

    async def _call(self, method: str, data: dict[str, Any]) -> str:
        body = await self._request(method, data)
        return str((body.get("result") or {}).get("message_id", ""))

    def _handle(self, method: str, response: httpx.Response) -> dict[str, Any]:
        if 200 <= response.status_code < 300:
            body: dict[str, Any] = response.json()
            if not body.get("ok"):
                raise TelegramAPIError(
                    f"telegram {method} failed: {body.get('description')}", retryable=False
                )
            return body

        if response.status_code == 429:
            retry_after = _retry_after(response)
            raise TelegramAPIError(
                "telegram rate limited",
                retryable=True,
                retry_after=retry_after,
                status_code=429,
            )
        if response.status_code == 409:
            raise TelegramAPIError(
                f"telegram {method} conflict ({response.text[:200]})",
                retryable=False,
                status_code=409,
            )
        if response.status_code in (400, 403):
            raise TelegramAPIError(
                f"telegram {method} rejected ({response.text[:200]})",
                retryable=False,
                status_code=response.status_code,
            )
        # 5xx / network → retryable
        raise TelegramAPIError(
            f"telegram {method} transport error ({response.status_code})",
            retryable=True,
            status_code=response.status_code,
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _photo_attachment(msg: dict[str, Any]) -> Attachment:
    photos = msg.get("photo") or []
    best = photos[-1] if photos else {}
    return Attachment(
        kind="photo",
        file_id=str(best.get("file_id", "")),
        mime_type="image/jpeg",
        size=best.get("file_size"),
        caption=msg.get("caption"),
    )


def _doc_attachment(msg: dict[str, Any]) -> Attachment:
    doc = msg.get("document") or {}
    return Attachment(
        kind="document",
        file_id=str(doc.get("file_id", "")),
        mime_type=doc.get("mime_type"),
        size=doc.get("file_size"),
        caption=msg.get("caption"),
    )


def _retry_after(response: httpx.Response) -> float | None:
    try:
        params = response.json().get("parameters") or {}
        val = params.get("retry_after")
        return float(val) if val is not None else None
    except Exception:
        return None
