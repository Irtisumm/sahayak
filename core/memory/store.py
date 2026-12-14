"""Structured memory store + lifecycle (Phase 02 Workstreams A, C, E).

``MemoryStore`` is the replaceable seam; ``SqliteMemoryStore`` is the default
implementation and is dialect-agnostic (plain SQLAlchemy against an
``AsyncSession``), so it runs on SQLite (LITE default) and Postgres alike.

Lifecycle guarantees enforced here:

- **Dedupe:** repeating the same (key, value) is a no-op (``dedupe_hash``).
- **Supersede, never silent overwrite:** a newer explicit value marks the old row
  ``superseded`` and links it via ``superseded_by``; history stays auditable.
- **Conflict refusal:** an *inferred* claim never overwrites an *explicit* active
  fact - the write is refused as ``conflict``.
- **Forgotten stays forgotten:** a forgotten key is not resurrected by inference;
  only an explicit user statement relearns it.
- **Secrets refused:** credential-shaped content is never stored.
- **Bounded growth:** per-user caps evict the least salient, oldest rows.

No model calls happen in this module, so it is safe inside short transactions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ForgottenFact, MemoryEmbedding, MemoryEpisode, MemoryFact
from core.memory.facts import (
    ACTIVE,
    EXPIRED,
    EXPLICIT_USER,
    FORGOTTEN,
    SUPERSEDED,
    Fact,
    canonical_key,
    contains_secret,
    episode_hash,
    fact_hash,
    fold_bengali,
)

OUTCOME_CREATED = "created"
OUTCOME_UPDATED = "updated"
OUTCOME_SUPERSEDED = "superseded"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_CONFLICT = "conflict"
OUTCOME_REFUSED = "refused_secret"

DEFAULT_MAX_EPISODES = 200
DEFAULT_MAX_FACTS = 400
# Facts at/above this confidence that the user stated explicitly are "important"
# and are never evicted by the growth cap (see _prune_facts).
IMPORTANT_MIN_CONFIDENCE = 0.8

log = structlog.get_logger("core.memory.store")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(slots=True)
class FactRow:
    """A persisted fact as returned to callers."""

    id: int
    key: str
    value: str
    value_type: str
    confidence: float
    status: str
    language: str | None
    source_text: str | None
    source_message_id: int | None
    source_kind: str | None
    observed_at: datetime | None
    valid_to: datetime | None


@dataclass(slots=True)
class EpisodeRow:
    id: int
    kind: str
    summary: str
    salience: float
    keywords: str | None
    source_message_id: int | None
    occurred_at: datetime | None


class MemoryStore(Protocol):
    """Replaceable structured-memory seam."""

    name: str
    max_facts: int

    async def upsert_fact(
        self,
        session: AsyncSession,
        user_id: object,
        fact: Fact,
        *,
        source_message_id: int | None = None,
    ) -> str: ...

    async def active_facts(
        self, session: AsyncSession, user_id: object, *, key: str | None = None, limit: int = 50
    ) -> list[FactRow]: ...

    async def forget(self, session: AsyncSession, user_id: object, key: str) -> int: ...

    async def expire_due(self, session: AsyncSession, user_id: object) -> int: ...

    async def store_embedding(
        self,
        session: AsyncSession,
        user_id: object,
        target_kind: str,
        target_id: int,
        model_id: str,
        vector: list[float],
        *,
        content_hash: str | None = None,
    ) -> None: ...

    async def delete_embeddings_for(
        self, session: AsyncSession, user_id: object, target_kind: str, target_id: int
    ) -> int: ...

    async def load_vectors(
        self, session: AsyncSession, user_id: object, model_id: str, target_kind: str
    ) -> dict[int, list[float]]: ...

    async def record_episode(
        self,
        session: AsyncSession,
        user_id: object,
        kind: str,
        summary: str,
        *,
        salience: float = 0.5,
        source_message_id: int | None = None,
        expires_at: datetime | None = None,
    ) -> bool: ...

    async def episodes(
        self, session: AsyncSession, user_id: object, *, limit: int = 20
    ) -> list[EpisodeRow]: ...


class SqliteMemoryStore:
    """Default store (works on SQLite and Postgres)."""

    name = "sqlite"

    def __init__(
        self,
        *,
        max_episodes: int = DEFAULT_MAX_EPISODES,
        max_facts: int = DEFAULT_MAX_FACTS,
    ) -> None:
        self.max_episodes = max_episodes
        self.max_facts = max_facts

    # ── facts ───────────────────────────────────────────────────────────────

    async def upsert_fact(
        self,
        session: AsyncSession,
        user_id: object,
        fact: Fact,
        *,
        source_message_id: int | None = None,
    ) -> str:
        key = canonical_key(fact.key)
        value = fold_bengali(fact.value).strip()
        if not key or not value:
            return OUTCOME_CONFLICT
        # A credential-shaped KEY is as sensitive as a credential-shaped value.
        if (
            contains_secret(key)
            or contains_secret(value)
            or contains_secret(fact.source_text or "")
        ):
            return OUTCOME_REFUSED

        now = _utcnow()
        digest = fact_hash(user_id, key, value)

        # Idempotent: exact same (key, value) active row already present.
        existing_dup = await session.scalar(
            select(MemoryFact).where(
                MemoryFact.user_id == user_id,
                MemoryFact.status == ACTIVE,
                MemoryFact.key == key,
                MemoryFact.dedupe_hash == digest,
            )
        )
        if existing_dup is not None:
            return OUTCOME_DUPLICATE

        current = await session.scalar(
            select(MemoryFact).where(
                MemoryFact.user_id == user_id,
                MemoryFact.status == ACTIVE,
                MemoryFact.key == key,
            )
        )

        if current is not None:
            # Forgotten/tombstoned key: only an explicit statement may relearn.
            tombstoned = await session.scalar(
                select(ForgottenFact).where(
                    ForgottenFact.user_id == user_id, ForgottenFact.key == key
                )
            )
            if tombstoned is not None and fact.source_kind != EXPLICIT_USER:
                return OUTCOME_CONFLICT
            # Uncertain inference must never silently overwrite an explicit fact.
            if fact.source_kind != EXPLICIT_USER and current.source_kind == EXPLICIT_USER:
                return OUTCOME_CONFLICT
            # Mark the old value superseded FIRST (the partial unique index allows
            # only one active row per key), then insert the new value under a
            # savepoint so a concurrent loser cannot poison the session.
            await session.execute(
                update(MemoryFact)
                .where(MemoryFact.id == current.id)
                .values(status=SUPERSEDED, updated_at=now)
            )
            new_row = self._build_row(user_id, key, value, digest, fact, source_message_id, now)
            try:
                async with session.begin_nested():
                    session.add(new_row)
                    await session.flush()
            except IntegrityError:
                return OUTCOME_DUPLICATE
            await session.execute(
                update(MemoryFact)
                .where(MemoryFact.id == current.id)
                .values(superseded_by=new_row.id)
            )
            # Invalidate the superseded value's vectors: a correction must not
            # leave stale semantic evidence retrievable.
            await self.delete_embeddings_for(session, user_id, "fact", int(current.id))
            if tombstoned is not None:
                await session.execute(
                    delete(ForgottenFact).where(
                        ForgottenFact.user_id == user_id, ForgottenFact.key == key
                    )
                )
            await self._prune_facts(session, user_id)
            return OUTCOME_SUPERSEDED

        tombstoned = await session.scalar(
            select(ForgottenFact).where(ForgottenFact.user_id == user_id, ForgottenFact.key == key)
        )
        if tombstoned is not None:
            if fact.source_kind != EXPLICIT_USER:
                return OUTCOME_CONFLICT
            await session.execute(
                delete(ForgottenFact).where(
                    ForgottenFact.user_id == user_id, ForgottenFact.key == key
                )
            )

        new_row = self._build_row(user_id, key, value, digest, fact, source_message_id, now)
        try:
            async with session.begin_nested():
                session.add(new_row)
                await session.flush()
        except IntegrityError:
            # A concurrent writer already holds the active slot for this key; the
            # partial unique index rejected ours -> treat the loser as a duplicate.
            return OUTCOME_DUPLICATE
        await self._prune_facts(session, user_id)
        return OUTCOME_CREATED

    @staticmethod
    def _build_row(
        user_id: object,
        key: str,
        value: str,
        digest: str,
        fact: Fact,
        source_message_id: int | None,
        now: datetime,
    ) -> MemoryFact:
        return MemoryFact(
            user_id=user_id,
            key=key,
            value=value,
            value_type=fact.value_type,
            confidence=fact.confidence,
            status=ACTIVE,
            language=fact.language,
            source_message_id=source_message_id,
            source_text=(fact.source_text or None),
            source_kind=fact.source_kind,
            observed_at=fact.observed_at or now,
            valid_from=fact.valid_from,
            valid_to=fact.valid_to,
            dedupe_hash=digest,
            updated_at=now,
        )

    async def active_facts(
        self, session: AsyncSession, user_id: object, *, key: str | None = None, limit: int = 50
    ) -> list[FactRow]:
        stmt = select(MemoryFact).where(MemoryFact.user_id == user_id, MemoryFact.status == ACTIVE)
        if key is not None:
            stmt = stmt.where(MemoryFact.key == canonical_key(key))
        stmt = stmt.order_by(MemoryFact.updated_at.desc(), MemoryFact.id.desc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
        return [
            FactRow(
                id=r.id,
                key=r.key,
                value=r.value,
                value_type=r.value_type,
                confidence=r.confidence,
                status=r.status,
                language=r.language,
                source_text=r.source_text,
                source_message_id=r.source_message_id,
                source_kind=r.source_kind,
                observed_at=r.observed_at,
                valid_to=r.valid_to,
            )
            for r in rows
        ]

    async def forget(self, session: AsyncSession, user_id: object, key: str) -> int:
        """Mark the active fact for ``key`` as forgotten and tombstone the key."""
        canon = canonical_key(key)
        if not canon:
            return 0
        now = _utcnow()
        doomed = (
            (
                await session.execute(
                    select(MemoryFact.id).where(
                        MemoryFact.user_id == user_id,
                        MemoryFact.status == ACTIVE,
                        MemoryFact.key == canon,
                    )
                )
            )
            .scalars()
            .all()
        )
        result = await session.execute(
            update(MemoryFact)
            .where(
                MemoryFact.user_id == user_id,
                MemoryFact.status == ACTIVE,
                MemoryFact.key == canon,
            )
            .values(status=FORGOTTEN, updated_at=now)
        )
        changed = int(getattr(result, "rowcount", 0) or 0)
        # Invalidate vectors so forgotten content cannot be retrieved semantically.
        for row_id in doomed:
            await self.delete_embeddings_for(session, user_id, "fact", int(row_id))
        existing = await session.scalar(
            select(ForgottenFact).where(
                ForgottenFact.user_id == user_id, ForgottenFact.key == canon
            )
        )
        if existing is None:
            session.add(ForgottenFact(user_id=user_id, key=canon))
        await session.flush()
        return changed

    async def expire_due(self, session: AsyncSession, user_id: object) -> int:
        """Flip time-limited active facts to ``expired`` once ``valid_to`` passes."""
        result = await session.execute(
            update(MemoryFact)
            .where(
                MemoryFact.user_id == user_id,
                MemoryFact.status == ACTIVE,
                MemoryFact.valid_to.is_not(None),
                MemoryFact.valid_to < _utcnow(),
            )
            .values(status=EXPIRED, updated_at=_utcnow())
        )
        return int(getattr(result, "rowcount", 0) or 0)

    # ── embeddings (Phase 02B) ──────────────────────────────────────────────

    async def store_embedding(
        self,
        session: AsyncSession,
        user_id: object,
        target_kind: str,
        target_id: int,
        model_id: str,
        vector: list[float],
        *,
        content_hash: str | None = None,
    ) -> None:
        """Upsert the vector for a target under a specific embedding model."""
        existing = await session.scalar(
            select(MemoryEmbedding).where(
                MemoryEmbedding.user_id == user_id,
                MemoryEmbedding.target_kind == target_kind,
                MemoryEmbedding.target_id == target_id,
                MemoryEmbedding.model_id == model_id,
            )
        )
        if existing is not None:
            existing.vector = vector
            existing.dim = len(vector)
            existing.content_hash = content_hash
            return
        session.add(
            MemoryEmbedding(
                user_id=user_id,
                target_kind=target_kind,
                target_id=target_id,
                model_id=model_id,
                dim=len(vector),
                vector=vector,
                content_hash=content_hash,
            )
        )
        await session.flush()

    async def delete_embeddings_for(
        self, session: AsyncSession, user_id: object, target_kind: str, target_id: int
    ) -> int:
        """Invalidate every vector for a target (used on correction/forgetting)."""
        result = await session.execute(
            delete(MemoryEmbedding).where(
                MemoryEmbedding.user_id == user_id,
                MemoryEmbedding.target_kind == target_kind,
                MemoryEmbedding.target_id == target_id,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def load_vectors(
        self, session: AsyncSession, user_id: object, model_id: str, target_kind: str
    ) -> dict[int, list[float]]:
        """Vectors for the ACTIVE model only (stale models are ignored → reindex)."""
        rows = (
            await session.execute(
                select(MemoryEmbedding.target_id, MemoryEmbedding.vector).where(
                    MemoryEmbedding.user_id == user_id,
                    MemoryEmbedding.model_id == model_id,
                    MemoryEmbedding.target_kind == target_kind,
                )
            )
        ).all()
        out: dict[int, list[float]] = {}
        for target_id, vector in rows:
            if isinstance(vector, list):
                out[int(target_id)] = vector
        return out

    async def _prune_facts(self, session: AsyncSession, user_id: object) -> int:
        """Trim ACTIVE facts above the cap, but NEVER silently drop important ones.

        Important = explicitly user-stated AND high confidence. If honouring the cap
        would require discarding important facts, the cap is deliberately exceeded
        and a warning is logged: losing a fact the user themselves stated is worse
        than a slightly larger table.
        """
        total = await session.scalar(
            select(func.count())
            .select_from(MemoryFact)
            .where(MemoryFact.user_id == user_id, MemoryFact.status == ACTIVE)
        )
        overflow = int(total or 0) - self.max_facts
        if overflow <= 0:
            return 0
        victims = (
            (
                await session.execute(
                    select(MemoryFact.id)
                    .where(
                        MemoryFact.user_id == user_id,
                        MemoryFact.status == ACTIVE,
                        (MemoryFact.source_kind != EXPLICIT_USER)
                        | (MemoryFact.confidence < IMPORTANT_MIN_CONFIDENCE),
                    )
                    .order_by(MemoryFact.confidence.asc(), MemoryFact.updated_at.asc())
                    .limit(overflow)
                )
            )
            .scalars()
            .all()
        )
        if victims:
            await session.execute(delete(MemoryFact).where(MemoryFact.id.in_(list(victims))))
        if len(victims) < overflow:
            log.warning(
                "memory.prune_cap_exceeded",
                user_id=str(user_id),
                kept_important=overflow - len(victims),
            )
        return len(victims)

    # ── episodes ────────────────────────────────────────────────────────────

    async def record_episode(
        self,
        session: AsyncSession,
        user_id: object,
        kind: str,
        summary: str,
        *,
        salience: float = 0.5,
        source_message_id: int | None = None,
        expires_at: datetime | None = None,
    ) -> bool:
        text = fold_bengali(summary).strip()
        if not text or contains_secret(text):
            return False
        digest = episode_hash(user_id, kind, text)
        exists = await session.scalar(
            select(MemoryEpisode.id).where(
                MemoryEpisode.user_id == user_id, MemoryEpisode.dedupe_hash == digest
            )
        )
        if exists is not None:
            return False
        from core.memory.facts import tokens

        session.add(
            MemoryEpisode(
                user_id=user_id,
                kind=kind,
                summary=text[:500],
                salience=salience,
                keywords=" ".join(tokens(text)[:20]),
                source_message_id=source_message_id,
                occurred_at=_utcnow(),
                expires_at=expires_at,
                dedupe_hash=digest,
            )
        )
        await session.flush()
        await self._prune_episodes(session, user_id)
        return True

    async def episodes(
        self, session: AsyncSession, user_id: object, *, limit: int = 20
    ) -> list[EpisodeRow]:
        rows = (
            (
                await session.execute(
                    select(MemoryEpisode)
                    .where(
                        MemoryEpisode.user_id == user_id,
                        (MemoryEpisode.expires_at.is_(None))
                        | (MemoryEpisode.expires_at > _utcnow()),
                    )
                    .order_by(MemoryEpisode.salience.desc(), MemoryEpisode.occurred_at.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            EpisodeRow(
                id=r.id,
                kind=r.kind,
                summary=r.summary,
                salience=r.salience,
                keywords=r.keywords,
                source_message_id=r.source_message_id,
                occurred_at=r.occurred_at,
            )
            for r in rows
        ]

    async def _prune_episodes(self, session: AsyncSession, user_id: object) -> int:
        total = await session.scalar(
            select(func.count()).select_from(MemoryEpisode).where(MemoryEpisode.user_id == user_id)
        )
        overflow = int(total or 0) - self.max_episodes
        if overflow <= 0:
            return 0
        victims = (
            (
                await session.execute(
                    select(MemoryEpisode.id)
                    .where(MemoryEpisode.user_id == user_id)
                    .order_by(MemoryEpisode.salience.asc(), MemoryEpisode.occurred_at.asc())
                    .limit(overflow)
                )
            )
            .scalars()
            .all()
        )
        if victims:
            await session.execute(delete(MemoryEpisode).where(MemoryEpisode.id.in_(list(victims))))
        return len(victims)


def build_default_store() -> MemoryStore:
    return SqliteMemoryStore()
