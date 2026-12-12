"""Outbox dispatcher (PROJECT_PLAN.md 4.4.2 component C27 + Step 2 B7).

Dispatch is done with an *atomic claim* so that concurrent dispatchers cannot
double-send the same row (LITE MODE runs ``dispatcher_loop`` every second while
``process_event`` also enqueues ``dispatch_outbox`` on the InlineQueue, and
SQLite has no ``FOR UPDATE SKIP LOCKED``). A row is claimed with a conditional
``UPDATE`` from ``pending`` → ``sending``; only the coroutine whose UPDATE
matched a row (``rowcount == 1``) proceeds to send it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.channels.schema import OutgoingMessage
from core.channels.telegram import TelegramAPIError
from core.db.models import Message, Outbox

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("core.gateway.outbox")

_MAX_ATTEMPTS = 6
_CLAIM_TIMEOUT_SECONDS = 60


async def dispatch_outbox(deps: Deps) -> int:
    """Send every due pending outbox row; returns the number sent this run."""
    sent = 0
    async with deps.session_factory() as session:
        await _recover_expired_claims(session)
        pending_ids = await _due_pending_ids(session)
        for oid in pending_ids:
            if not await _try_claim(session, oid):
                continue
            row = await session.get(Outbox, oid)
            if row is None:
                continue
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
                        row.status = "pending"
                        log.info("outbox.retry_scheduled", id=row.id, backoff=backoff)
                else:
                    row.status = "dead"
                    log.error("outbox.non_retryable", id=row.id, error=str(exc))
            except Exception:
                row.attempts = (row.attempts or 0) + 1
                if row.attempts >= _MAX_ATTEMPTS:
                    row.status = "dead"
                else:
                    backoff = min(2**row.attempts, 300)
                    row.next_try_at = _now() + timedelta(seconds=backoff)
                    row.status = "pending"
                log.exception("outbox.error", id=row.id)
        await session.commit()
    return sent


async def _recover_expired_claims(session: AsyncSession) -> None:
    """Return timed-out ``sending`` rows to ``pending`` so they can be retried."""
    await session.execute(
        update(Outbox)
        .where(Outbox.status == "sending", Outbox.locked_until < func.now())
        .values(status="pending")
    )


async def _due_pending_ids(session: AsyncSession) -> list[int]:
    stmt = (
        select(Outbox.id)
        .where(Outbox.status == "pending", Outbox.next_try_at <= func.now())
        .order_by(Outbox.id)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _try_claim(session: AsyncSession, oid: int) -> bool:
    """Atomically claim ``oid`` if it is still pending; True only for the winner."""
    result = await session.execute(
        update(Outbox)
        .where(Outbox.id == oid, Outbox.status == "pending")
        .values(status="sending", locked_until=_now() + timedelta(seconds=_CLAIM_TIMEOUT_SECONDS))
    )
    return getattr(result, "rowcount", 0) == 1


async def _store_message_id(session: AsyncSession, row: Outbox, message_id: str) -> None:
    payload = row.payload or {}
    mid = payload.get("_message_id")
    if mid is None:
        return
    message = await session.get(Message, int(mid))
    if message is not None:
        message.channel_message_id = message_id


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
