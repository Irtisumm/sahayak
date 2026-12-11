"""Outbox dispatcher (PROJECT_PLAN.md 4.4.2 component C27 + Step 2 B7)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.channels.schema import OutgoingMessage
from core.channels.telegram import TelegramAPIError
from core.db.models import Message, Outbox

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("core.gateway.outbox")

_MAX_ATTEMPTS = 6


async def dispatch_outbox(deps: Deps) -> int:
    """Send every due pending outbox row; returns the number sent this run."""
    sent = 0
    async with deps.session_factory() as session:
        rows = await _claim_due(session)
        for row in rows:
            adapter = deps.adapters.get(row.channel or "")
            if adapter is None:
                log.error("outbox.missing_adapter", channel=row.channel)
                row.status = "dead"
                continue
            try:
                reply = OutgoingMessage.model_validate(row.payload)
                message_id = await adapter.send(row.chat_id or "", reply)
                row.status = "sent"
                await _store_message_id(session, row, message_id)
                sent += 1
            except TelegramAPIError as exc:
                if exc.retryable:
                    row.attempts = (row.attempts or 0) + 1
                    if row.attempts >= _MAX_ATTEMPTS:
                        row.status = "dead"
                        log.error("outbox.dead_after_retries", id=row.id, attempts=row.attempts)
                    else:
                        backoff = min(2**row.attempts, 300)
                        row.next_try_at = _now() + timedelta(seconds=backoff)
                        log.info("outbox.retry_scheduled", id=row.id, backoff=backoff)
                else:
                    row.status = "dead"
                    log.error("outbox.non_retryable", id=row.id, error=str(exc))
            except Exception:
                row.attempts = (row.attempts or 0) + 1
                if row.attempts >= _MAX_ATTEMPTS:
                    row.status = "dead"
                else:
                    row.next_try_at = _now() + timedelta(seconds=min(2**row.attempts, 300))
                log.exception("outbox.error", id=row.id)
        await session.commit()
    return sent


async def _claim_due(session: AsyncSession) -> list[Outbox]:
    stmt = (
        select(Outbox)
        .where(Outbox.status == "pending", Outbox.next_try_at <= func.now())
        .order_by(Outbox.id)
    )
    if session.bind is not None and _dialect(session) == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _store_message_id(session: AsyncSession, row: Outbox, message_id: str) -> None:
    payload = row.payload or {}
    mid = payload.get("_message_id")
    if mid is None:
        return
    message = await session.get(Message, int(mid))
    if message is not None:
        message.channel_message_id = message_id


def _dialect(session: AsyncSession) -> str:
    bind = session.get_bind()
    return getattr(bind.dialect, "name", "")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
