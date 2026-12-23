"""Gateway — verifies, journals and enqueues inbound messages (Step 2 B4)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from core.gateway import inbox
from core.security.error_sanitizer import redact_payload

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("core.gateway")


class Gateway:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps

    async def ingest(self, channel: str, payload: dict[str, Any]) -> None:
        adapter = self.deps.adapters.get(channel)
        if adapter is None:
            log.error("gateway.unknown_channel", channel=channel)
            return

        try:
            msg = await adapter.parse(payload)
        except Exception:
            log.exception("gateway.parse_error", channel=channel)
            return
        if msg is None:
            return  # ignored update (edited_message, channel_post, service, …)

        async with self.deps.session_factory() as session:
            identity = await self.deps.auth.resolve_allowed_identity(
                session, channel, msg.sender.channel_user_id
            )
            if identity is None:
                await self.deps.auth.record_rejected(session, channel, msg.sender.channel_user_id)
                await session.commit()
                return

            event = await inbox.insert_event_idempotent(
                session, channel, msg.channel_message_id, redact_payload(payload)
            )
            if event is None:
                await session.commit()
                return  # duplicate update

            conversation = await inbox.upsert_conversation(
                session, channel, msg.chat_id, identity.user_id
            )
            await inbox.insert_inbound_message(session, conversation, msg, event.id)
            await session.commit()
            event_id = event.id

        await self.deps.queue.enqueue("process_event", event_id=str(event_id))
