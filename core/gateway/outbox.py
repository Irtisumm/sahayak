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
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.channels.schema import OutgoingDocument, OutgoingMessage
from core.channels.telegram import TelegramAPIError
from core.db.models import Event, Message, Outbox

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("core.gateway.outbox")

_MAX_ATTEMPTS = 6
# Long enough for one bounded send/recovery (Telegram HTTP timeout 30s plus
# bounded R2 retries). A restarted single-instance runtime reclaims abandoned
# claims immediately at startup instead of waiting for this lease to expire.
_CLAIM_TIMEOUT_SECONDS = 300


async def recover_abandoned_claims(deps: Deps) -> dict[str, int]:
    """Reclaim DB work abandoned by a previous process at Lite startup.

    Callers MUST hold the single-instance runtime lock before calling this:
    every other Lite process is gone, so a ``sending`` outbox row or a claimed
    pending event belongs to a dead process. Never call it while another
    dispatcher or worker may be live. Claims are returned to the normal
    claim-based path; no outbox row or event payload is deleted.

    At-least-once delivery still applies: a row sent just before a crash is
    resent because its outcome was never recorded.
    """
    async with deps.session_factory() as session:
        outbox_result = await session.execute(
            update(Outbox)
            .where(Outbox.status == "sending")
            .values(status="pending", locked_until=None)
        )
        # Pending events with a retained lease token can be re-enqueued and
        # reclaimed immediately once the token is released. Processed/failed
        # events are never touched.
        event_result = await session.execute(
            update(Event)
            .where(Event.status == "pending", Event.claim_token.is_not(None))
            .values(claim_token=None, claimed_at=None)
        )
        await session.commit()
    counts = {
        "outbox_sending": int(getattr(outbox_result, "rowcount", 0) or 0),
        "events_claimed": int(getattr(event_result, "rowcount", 0) or 0),
    }
    log.info("recovery.startup_claims_reset", **counts)
    return counts


async def dispatch_outbox(deps: Deps) -> int:
    """Send every due pending outbox row; returns the number sent this run.

    Phase 01B (short transactions): the Telegram network call happens with NO
    open database transaction. Phase 1 claims rows and commits; phase 2 sends;
    phase 3 records the outcome in short per-row transactions. Crash between
    send and record → the claim expires → the row is resent (at-least-once
    delivery — exactly-once is NOT guaranteed for external Telegram sends).
    """
    sent = 0

    # Phase 1 — claim due rows (short transaction). Also re-enqueues any
    # pending event that is currently claimable (a crashed worker's expired
    # lease, or an event released on cancellation), so unprocessed events are
    # never stranded (Phase 01B Task A). Recovery is read-only: tokens are
    # retained and re-claimability comes from the lease-expiry predicate.
    claimed: list[dict[str, Any]] = []
    async with deps.session_factory() as session:
        from core.gateway.events import recover_stale_event_claims

        for recovered_id in await recover_stale_event_claims(session):
            log.info("event.recovered_claimable", event_id=str(recovered_id))
            try:
                await deps.queue.enqueue("process_event", event_id=str(recovered_id))
            except Exception:
                # Not stranding: the event stays pending+claimable, so the next
                # sweep returns it again (no token was cleared).
                log.exception("event.recovery_reenqueue_failed", event_id=str(recovered_id))
        recovered_claims = await _recover_expired_claims(session)
        pending_ids = await _due_pending_ids(session)
        for oid in pending_ids:
            claimed_until = await _try_claim(session, oid)
            if claimed_until is None:
                continue
            row = await session.get(Outbox, oid)
            if row is None:
                continue
            if deps.adapters.get(row.channel or "") is None:
                log.error("outbox.missing_adapter", channel=row.channel)
                row.status = "dead"
                continue
            claimed.append(
                {
                    "id": row.id,
                    "channel": row.channel,
                    "chat_id": row.chat_id or "",
                    "dedupe_key": row.dedupe_key,
                    "claimed_until": claimed_until,
                    "payload": dict(row.payload or {}),
                }
            )
        await session.commit()
        if recovered_claims:
            log.warning("outbox.recovered_expired_claims", count=recovered_claims)

    # Phase 2 — send (no database transaction held during network I/O).
    for item in claimed:
        # A large batch or a slow recovery can outlive the original batch-wide
        # claim deadline. Renew this row's lease with a conditional UPDATE
        # before sending; if another dispatcher already recovered the expired
        # row, this dispatcher lost ownership and must NOT send it.
        if not await _renew_claim(deps, item["id"], item["claimed_until"]):
            log.warning("outbox.claim_lost", id=item["id"])
            continue
        outcome: tuple[str, str]
        try:
            adapter = deps.adapters.get(item["channel"] or "")
            if adapter is None:
                outcome = ("dead", "missing adapter")
            elif item["payload"].get("type") == "document":
                document = OutgoingDocument.model_validate(item["payload"])
                # Optional R2 recovery may materialize only a verified missing
                # artifact. The row is still sent only after Telegram succeeds.
                from apps.agent_artifact_recovery import recover_missing_document

                await recover_missing_document(
                    document.path,
                    settings=deps.settings,
                    dedupe_key=item.get("dedupe_key"),
                )
                message_id = await adapter.send_document(
                    item["chat_id"], document.path, caption=document.caption
                )
                outcome = ("sent", message_id)
            else:
                reply = OutgoingMessage.model_validate(item["payload"])
                message_id = await adapter.send(item["chat_id"], reply)
                outcome = ("sent", message_id)
        except TelegramAPIError as exc:
            outcome = ("retryable_error", str(exc)) if exc.retryable else ("dead", str(exc))
        except Exception as exc:
            outcome = ("error", str(exc))

        # Phase 3 — record the outcome (short per-row transaction).
        async with deps.session_factory() as session:
            row = await session.get(Outbox, item["id"])
            if row is None:
                continue
            if outcome[0] == "sent":
                row.status = "sent"
                await _store_message_id(session, row, outcome[1])
                sent += 1
            elif outcome[0] == "retryable_error" or outcome[0] == "error":
                row.attempts = (row.attempts or 0) + 1
                if row.attempts >= _MAX_ATTEMPTS:
                    row.status = "dead"
                    if outcome[0] == "retryable_error":
                        log.error("outbox.dead_after_retries", id=row.id, attempts=row.attempts)
                    else:
                        log.error(
                            "outbox.error",
                            id=row.id,
                            attempts=row.attempts,
                            error=outcome[1],
                        )
                else:
                    backoff = min(2**row.attempts, 300)
                    row.next_try_at = _now() + timedelta(seconds=backoff)
                    row.status = "pending"
                    if outcome[0] == "retryable_error":
                        log.info("outbox.retry_scheduled", id=row.id, backoff=backoff)
                    else:
                        log.error(
                            "outbox.error",
                            id=row.id,
                            attempts=row.attempts,
                            error=outcome[1],
                        )
            else:  # dead
                row.status = "dead"
                log.error("outbox.non_retryable", id=row.id, error=outcome[1])
            await session.commit()
    return sent


async def _recover_expired_claims(session: AsyncSession) -> int:
    """Return timed-out (or NULL-lease) ``sending`` rows to ``pending``."""
    result = await session.execute(
        update(Outbox)
        .where(
            Outbox.status == "sending",
            Outbox.locked_until.is_(None) | (Outbox.locked_until < _now()),
        )
        .values(status="pending", locked_until=None)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def _due_pending_ids(session: AsyncSession) -> list[int]:
    stmt = (
        select(Outbox.id)
        .where(
            Outbox.status == "pending",
            Outbox.next_try_at.is_(None) | (Outbox.next_try_at <= _now()),
        )
        .order_by(Outbox.id)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _try_claim(session: AsyncSession, oid: int) -> datetime | None:
    """Atomically claim ``oid`` if it is still pending; return the lease or None.

    Only the single winner (rowcount == 1) proceeds to send the row.
    """
    claimed_until = _now() + timedelta(seconds=_CLAIM_TIMEOUT_SECONDS)
    result = await session.execute(
        update(Outbox)
        .where(Outbox.id == oid, Outbox.status == "pending")
        .values(status="sending", locked_until=claimed_until)
    )
    if getattr(result, "rowcount", 0) == 1:
        return claimed_until
    return None


async def _renew_claim(deps: Deps, oid: int, claimed_until: datetime) -> bool:
    """Extend our own still-held claim; False means ownership was lost."""
    new_until = _now() + timedelta(seconds=_CLAIM_TIMEOUT_SECONDS)
    async with deps.session_factory() as session:
        result = await session.execute(
            update(Outbox)
            .where(
                Outbox.id == oid,
                Outbox.status == "sending",
                Outbox.locked_until == claimed_until,
            )
            .values(locked_until=new_until)
        )
        await session.commit()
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
