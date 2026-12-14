"""Phase 02 memory integration (Workstream F).

Thin, guarded glue between the chat pipeline and the new intelligent-memory
layer (``core.memory.{extraction,store,retrieval}``).

Design rules honoured here:

- **Never break a reply:** every call is wrapped so a memory-layer failure can
  only be logged, never propagated into the user's turn.
- **No model calls inside DB transactions:** extraction is pure/local and runs
  against an already-open session; nothing here performs network I/O.
- **No resurrection:** retrieval and recall consult the existing
  ``forgotten_facts`` tombstones, so a key forgotten by the Phase 01B lifecycle
  can never resurface through the new store.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ForgottenFact, UserPreference
from core.memory.embeddings import build_default_embedding_provider
from core.memory.extraction import build_default_extractor
from core.memory.facts import canonical_key, detect_language
from core.memory.retrieval import RetrievalResult, build_default_retriever
from core.memory.store import build_default_store

log = structlog.get_logger("apps.memory_v2")

_extractor = build_default_extractor()
_store = build_default_store()
_embeddings = build_default_embedding_provider()
_retriever = build_default_retriever(embeddings=_embeddings)


async def mirror_preference(
    session: AsyncSession,
    user_id: object,
    key: str,
    value: str,
    source_text: str | None = None,
) -> str:
    """Mirror a legacy ``user_prefs`` write into the structured store.

    This is what keeps the two layers from disagreeing: the legacy profile and
    ``memory_facts`` are written together, so there is one active value per key.
    """
    try:
        from core.memory.facts import Fact

        return await _store.upsert_fact(
            session,
            user_id,
            Fact(key=key, value=value, source_kind="explicit_user", source_text=source_text),
        )
    except Exception:
        log.warning("memory_v2.mirror_failed", key=key, error="memory_error")
        return "skipped"


def _utcnow() -> datetime:
    """Naive UTC, matching the timestamps the SQLite store writes."""
    return datetime.now(UTC).replace(tzinfo=None)


# The legacy profiler strips a leading temporal adverb from a fact value
# ("My codename is now X" / "আমি এখন ঢাকায় থাকি" -> "X" / "ঢাকা"); the structured
# extractor keeps it. Mirroring the structured value VERBATIM would therefore
# overwrite a clean legacy profile with "now X", so the same cleaning rule is
# applied before any legacy write.
_LEGACY_TEMPORAL_PREFIX_RE = re.compile(r"^(now|এখন)\s+", re.IGNORECASE)


def _legacy_value(value: str) -> str:
    """Normalise a structured value with the legacy profiler's cleaning rule."""
    return _LEGACY_TEMPORAL_PREFIX_RE.sub("", value.strip()).strip()


async def mirror_fact_to_legacy(
    session: AsyncSession,
    user_id: object,
    key: str,
    value: str,
    source_text: str | None = None,
) -> str:
    """Mirror a DURABLY committed structured fact into the legacy profile (D2).

    The counterpart to :func:`mirror_preference`. Without it a fact that only the
    structured rule extractor understands (e.g. an occupation read from
    "I work as a data engineer") lands in ``memory_facts`` while ``user_prefs``
    stays empty, so the two layers disagree about what the user said (defect D2).

    Semantics are gap-fill-first and timestamp-guarded:

    - no legacy row for the concept -> insert one (gap fill);
    - a legacy row already holds the same value -> no-op (``duplicate``);
    - a legacy row holds a DIFFERENT value -> overwrite ONLY when the structured
      commit is demonstrably newer than the legacy row. A value written while the
      old build was authoritative therefore stays authoritative (rollback
      safety), while an ordinary correction still propagates (``updated``).
    """
    try:
        canon = canonical_key(key)
        # Use the legacy value form so a mirror never rewrites a clean legacy
        # profile with a structured-only surface ("now X" / "এখন X").
        value = _legacy_value(value)
        if not canon or not value:
            return "skipped"
        rows = (
            (await session.execute(select(UserPreference).where(UserPreference.user_id == user_id)))
            .scalars()
            .all()
        )
        # Prefer an exact canonical-key row, else a same-concept row written under
        # a legacy surface form (e.g. "পেশা" for canonical "occupation").
        row = next((r for r in rows if r.key == canon), None)
        if row is None:
            row = next((r for r in rows if canonical_key(r.key) == canon), None)

        committed_at = _utcnow()
        if row is None:
            session.add(
                UserPreference(
                    user_id=user_id,
                    key=canon,
                    value=value,
                    source_text=source_text,
                    confidence=0.9,
                )
            )
            await session.flush()
            return "created"
        if row.value == value:
            return "duplicate"
        if row.updated_at is None or row.updated_at < committed_at:
            row.value = value
            row.source_text = source_text or row.source_text
            row.confidence = 0.9
            row.updated_at = committed_at
            await session.flush()
            return "updated"
        return "kept_legacy"
    except Exception:
        log.warning("memory_v2.legacy_mirror_failed", key=key, error="memory_error")
        return "skipped"


async def index_user(session: AsyncSession, user_id: object, *, limit: int = 200) -> dict[str, int]:
    """Embed stored facts/episodes for the ACTIVE model (reindex-safe, no retries).

    MUST be called OUTSIDE a write transaction: it performs network I/O against
    the local Ollama. Vectors for a different ``model_id`` are left untouched and
    ignored by retrieval until this runs again, so a model change degrades to
    keyword-only instead of mixing incompatible dimensions.

    Anti-resurrection guard: after embedding, only targets that are STILL active
    are written. A correction or forgetting that lands while embeddings are in
    flight therefore cannot have its vector recreated.
    """
    stats = {"facts": 0, "episodes": 0, "skipped": 0}
    try:
        if not await _embeddings.ensure_available():
            return stats
        facts = await _store.active_facts(session, user_id, limit=limit)
        if facts:
            vectors = await _embeddings.embed([f"{f.key} {f.value}" for f in facts])
            if vectors:
                # Re-read the active set AFTER the network call: anything corrected
                # or forgotten meanwhile must not get a fresh vector.
                still_active = {
                    f.id for f in await _store.active_facts(session, user_id, limit=limit)
                }
                for fact, vec in zip(facts, vectors, strict=False):
                    if int(fact.id) not in still_active:
                        stats["skipped"] += 1
                        continue
                    await _store.store_embedding(
                        session, user_id, "fact", int(fact.id), _embeddings.model_id, vec
                    )
                    stats["facts"] += 1
            else:
                stats["skipped"] = len(facts)
        episodes = await _store.episodes(session, user_id, limit=limit)
        if episodes:
            ep_vecs = await _embeddings.embed([e.summary for e in episodes])
            if ep_vecs:
                still_active_eps = {
                    e.id for e in await _store.episodes(session, user_id, limit=limit)
                }
                for episode, vec in zip(episodes, ep_vecs, strict=False):
                    if int(episode.id) not in still_active_eps:
                        continue
                    await _store.store_embedding(
                        session, user_id, "episode", int(episode.id), _embeddings.model_id, vec
                    )
                    stats["episodes"] += 1
    except Exception:
        log.warning("memory_v2.index_failed", error="memory_error")
    return stats


async def forgotten_keys(session: AsyncSession, user_id: object) -> set[str]:
    rows = (
        (await session.execute(select(ForgottenFact.key).where(ForgottenFact.user_id == user_id)))
        .scalars()
        .all()
    )
    return {canonical_key(k) for k in rows if k}


async def ingest_turn(
    session: AsyncSession,
    user_id: object,
    text: str,
    *,
    source_message_id: int | None = None,
) -> dict[str, Any]:
    """Extract and persist facts/episodes from one user turn (best-effort)."""
    stats: dict[str, Any] = {"facts": 0, "episodes": 0, "refused": 0, "committed_keys": []}
    try:
        extracted = await _extractor.extract(text, source_kind="explicit_user")
        for fact in extracted:
            from core.memory.facts import Fact

            outcome = await _store.upsert_fact(
                session,
                user_id,
                Fact(
                    key=fact.key,
                    value=fact.value,
                    value_type=fact.value_type,
                    confidence=fact.confidence,
                    language=fact.language,
                    source_kind=fact.source_kind,
                    source_text=text[:200],
                ),
                source_message_id=source_message_id,
            )
            if outcome in {"created", "superseded", "duplicate"}:
                if outcome != "duplicate":
                    stats["facts"] += 1
                canon = canonical_key(fact.key)
                if canon:
                    stats["committed_keys"].append(canon)
                # D2: the structured fact is now durably committed - mirror it into
                # the legacy profile so the two stores cannot diverge.
                await mirror_fact_to_legacy(
                    session, user_id, fact.key, fact.value, source_text=text[:200]
                )
            elif outcome == "refused_secret":
                stats["refused"] += 1
        # Episodic: only substantial STATEMENTS become episodic memory. A
        # hypothetical or a negation ("If my test animal were a tiger", "My test
        # vehicle is not a Ferrari") must not be stored even as an episode, or it
        # could later surface as if it were something the user reported as true.
        from core.memory.extraction import STATEMENT, classify_statement

        if (
            len(text.strip()) >= 40
            and detect_language(text) in {"bn", "en", "mixed"}
            and classify_statement(text) == STATEMENT
        ):
            stored = await _store.record_episode(
                session,
                user_id,
                "experience",
                text,
                salience=0.4,
                source_message_id=source_message_id,
            )
            stats["episodes"] += int(stored)
    except Exception as exc:
        log.warning("memory_v2.ingest_failed", error=type(exc).__name__)
    return stats


async def recall(
    session: AsyncSession, user_id: object, query: str, *, limit: int = 5
) -> RetrievalResult:
    """Retrieve structured + episodic memory (tombstone + legacy-authority filtered).

    The legacy ``user_prefs`` profile is AUTHORITATIVE for any key it holds: a
    correction made while the old build was running must not be undone by a stale
    structured row. This was a demonstrated rollback/roll-forward defect - the
    Phase 02 retriever resurrected the pre-rollback value.
    """
    result = await _retriever.retrieve(session, user_id, query, limit=limit * 2)
    blocked = await forgotten_keys(session, user_id)
    if blocked:
        result.items = [i for i in result.items if not (i.key and canonical_key(i.key) in blocked)]
    legacy = await legacy_values(session, user_id)
    if legacy:
        result.items = [
            i
            for i in result.items
            if not (
                i.kind == "fact"
                and i.key
                and canonical_key(i.key) in legacy
                and i.value != legacy[canonical_key(i.key)]
            )
        ]
    result.items = result.items[:limit]
    return result


async def legacy_values(session: AsyncSession, user_id: object) -> dict[str, str]:
    """Current legacy profile as {canonical_key: value} - the authoritative view."""
    rows = (
        await session.execute(
            select(UserPreference.key, UserPreference.value).where(
                UserPreference.user_id == user_id
            )
        )
    ).all()
    return {canonical_key(k): v for k, v in rows if k}


async def knowledge_block(
    session: AsyncSession, user_id: object, query: str, *, limit: int = 4
) -> str:
    """Render a filtered knowledge block for prompt injection ('' when empty)."""
    try:
        result = await recall(session, user_id, query, limit=limit)
    except Exception:
        log.warning("memory_v2.recall_failed", error="memory_error")
        return ""
    return result.render()


async def recall_fact_pair(
    session: AsyncSession, user_id: object, query: str
) -> tuple[str, str] | None:
    """Best (canonical_key, value) for a query, tombstone-filtered (else None)."""
    try:
        result = await recall(session, user_id, query, limit=3)
    except Exception:
        return None
    blocked = await forgotten_keys(session, user_id)
    candidates = [
        item
        for item in result.items
        if item.kind == "fact"
        and item.key
        and item.value
        and canonical_key(item.key) not in blocked
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda i: i.score, reverse=True)
    # AMBIGUITY: two different keys scoring almost the same means the query does
    # not identify one entity ("what is my robot's name?" with two robots). Return
    # None rather than inventing a choice.
    if (
        len(candidates) > 1
        and candidates[0].key != candidates[1].key
        and (candidates[0].score - candidates[1].score) < 0.05
    ):
        return None
    top = candidates[0]
    if top.key is None or top.value is None:  # defensive: filtered above
        return None
    return top.key, top.value


async def llm_assist_ingest(
    deps: object,
    user_id: object,
    text: str,
    *,
    source_message_id: int | None = None,
) -> dict[str, Any]:
    """Bounded LLM-assisted extraction, run OUTSIDE any DB transaction.

    Gated so it costs nothing on ordinary turns: only a first-person statement for
    which the rule extractor found nothing is sent to the model. The model call
    happens with no session open; results are stored in a fresh short session.
    """
    stats: dict[str, Any] = {"facts": 0, "committed_keys": []}
    try:
        from core.memory.extraction import build_default_extractor
        from core.memory.llm_extraction import LLMAssistedExtractor, wants_llm_pass

        rules = build_default_extractor()
        rule_facts = await rules.extract(text)
        if not wants_llm_pass(text, rule_facts):
            return stats

        llm = getattr(deps, "llm", None)
        if llm is None:
            return stats
        extractor = LLMAssistedExtractor(llm)
        facts = await extractor.extract(text)  # network I/O, no DB session open
        if not facts:
            return stats

        from core.memory.facts import Fact

        async with deps.session_factory() as session:  # type: ignore[attr-defined]
            for fact in facts:
                outcome = await _store.upsert_fact(
                    session,
                    user_id,
                    Fact(
                        key=fact.key,
                        value=fact.value,
                        value_type=fact.value_type,
                        confidence=fact.confidence,
                        language=fact.language,
                        source_kind=fact.source_kind,
                        source_text=text[:200],
                    ),
                    source_message_id=source_message_id,
                )
                if outcome in {"created", "superseded", "duplicate"}:
                    if outcome != "duplicate":
                        stats["facts"] += 1
                    canon = canonical_key(fact.key)
                    if canon:
                        stats["committed_keys"].append(canon)
                    # D2: same structured -> legacy mirror as ingest_turn.
                    await mirror_fact_to_legacy(
                        session, user_id, fact.key, fact.value, source_text=text[:200]
                    )
            await session.commit()
    except Exception:
        log.warning("memory_v2.llm_ingest_failed", error="memory_error")
    return stats


async def forget_in_store(session: AsyncSession, user_id: object, key: str) -> int:
    """Mark the structured-store rows for ``key`` forgotten (tombstone-aware)."""
    try:
        return await _store.forget(session, user_id, key)
    except Exception:
        log.warning("memory_v2.forget_failed", error="memory_error")
        return 0


async def recall_fact_value(session: AsyncSession, user_id: object, query: str) -> str | None:
    """Best single fact value for a query, respecting tombstones (else None)."""
    pair = await recall_fact_pair(session, user_id, query)
    return pair[1] if pair else None
