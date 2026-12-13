"""Durable event claiming with lease recovery (Phase 01B Task A).

Claim/lease model for event processing:

- **Claim:** `claim_event` atomically writes a unique lease token into
  ``events.claim_token`` (with ``claimed_at``) while the row is still
  ``pending`` and not already leased. The token travels with the worker.
- **Finalize:** `finalize_event` atomically sets the terminal status AND
  clears the token in a WHERE clause that requires the worker's own token —
  a stale worker whose lease expired (token recovered/reassigned) matches
  zero rows and must not enqueue anything.
- **Recovery:** `recover_stale_event_claims` returns the ids of pending events
  that are currently CLAIMABLE (unclaimed, or lease expired) so the dispatcher
  can re-enqueue them. It is READ-ONLY: the token is deliberately retained, so
  a slow stale worker's `finalize_event` still matches zero rows and its result
  is discarded. Retaining the token (instead of clearing it) removes the
  stranding window where a cleared token plus a failed re-enqueue would leave a
  pending event invisible to the next sweep.

Transactions stay short: claim and finalize are single-statement updates;
the LLM/tool/network work happens between them with no transaction open.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Event

DEFAULT_LEASE_SECONDS = 600  # LLM calls can take minutes on local CPU


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def claim_event(
    session: AsyncSession, event_id: uuid.UUID, lease_seconds: int = DEFAULT_LEASE_SECONDS
) -> str | None:
    """Atomically claim a pending event; returns the lease token or None.

    A claim succeeds only when the event is ``pending`` and either unclaimed
    or its previous lease has expired. The token is durable: it survives in
    the database so a restarted process can identify abandoned claims.
    """
    token = uuid.uuid4().hex
    now = _utcnow_naive()
    lease_cutoff = now - timedelta(seconds=lease_seconds)
    result = await session.execute(
        update(Event)
        .where(
            Event.id == event_id,
            Event.status == "pending",
            Event.claim_token.is_(None) | (Event.claimed_at < lease_cutoff),
        )
        .values(claim_token=token, claimed_at=now)
    )
    await session.commit()
    if getattr(result, "rowcount", 0) == 1:
        return token
    return None


async def finalize_event(
    session: AsyncSession,
    event_id: uuid.UUID,
    token: str,
    status: str = "processed",
    *,
    commit: bool = True,
) -> bool:
    """Atomically complete a claimed event using the worker's own token.

    With ``commit=False`` the caller owns the transaction: the UPDATE stays
    uncommitted so the reply/outbox writes can join the SAME commit (single
    atomic finalization). Returns False (caller should roll back) when the
    token no longer matches — the claim expired and was reassigned, so a
    stale worker must discard its result.
    """
    result = await session.execute(
        update(Event)
        .where(
            Event.id == event_id,
            Event.claim_token == token,
        )
        .values(status=status, claim_token=None, claimed_at=None)
    )
    if commit:
        await session.commit()
    return getattr(result, "rowcount", 0) == 1


async def release_event(session: AsyncSession, event_id: uuid.UUID, token: str) -> bool:
    """Release a claim without changing status (shutdown/cancellation path).

    The event stays ``pending`` and unclaimed so a later run can process it.
    Matches only the holder of ``token`` — a stale worker releases nothing.
    """
    result = await session.execute(
        update(Event)
        .where(
            Event.id == event_id,
            Event.claim_token == token,
        )
        .values(claim_token=None, claimed_at=None)
    )
    await session.commit()
    return getattr(result, "rowcount", 0) == 1


async def recover_stale_event_claims(
    session: AsyncSession, lease_seconds: int = DEFAULT_LEASE_SECONDS
) -> list[uuid.UUID]:
    """Return pending events that are currently claimable (for re-enqueue).

    Read-only discovery — no token is cleared. An event is claimable when its
    status is ``pending`` and either it is unclaimed (e.g. released on a
    cancellation/shutdown) or its lease has expired. This single predicate is
    exactly the condition ``claim_event`` accepts, so the dispatcher can safely
    re-enqueue every id this returns and no event is ever stranded:

    - a crashed worker's claim (token retained, lease expired) is re-enqueued
      and reclaimed;
    - an event released by ``release_event`` (token cleared) is re-enqueued;
    - a fresh, unclaimed event that a racing sweep also sees is re-enqueued
      harmlessly (``claim_event`` is atomic — only one worker wins).
    """
    cutoff = _utcnow_naive() - timedelta(seconds=lease_seconds)
    abandoned_ids = (
        (
            await session.execute(
                select(Event.id).where(
                    Event.status == "pending",
                    Event.claim_token.is_(None) | (Event.claimed_at < cutoff),
                )
            )
        )
        .scalars()
        .all()
    )
    return list(abandoned_ids)


def claim_filters_for_test(event_id: uuid.UUID) -> list[object]:
    """Introspection helper for tests (kept trivial)."""
    return [Event.id == event_id]
