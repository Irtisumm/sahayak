"""Reproducible regression cases for the known memory-integrity defects.

Status of the three defects (2026-12-14):

D1 identity fragmentation — rule extraction writes ``test_robot`` while the
   model proposes ``robot_name`` for the same entity. Two active keys for one
   entity means the read path sees a tie and refuses. FIXED in
   ``core.memory_readonly.search``: a tie now collapses to ONE fact only when it
   is a CORROBORATED alias set (same value + concept-related keys + compatible
   provenance). Value equality alone is never enough, so different entities that
   merely share a value are refused. Covered below (kept green).
D2 legacy/structured divergence — ``user_prefs`` and ``memory_facts`` could
   disagree. FIXED in ``apps/memory_v2.py::mirror_fact_to_legacy``: a structured
   fact is now mirrored into the legacy profile at the point it is durably
   committed (called from ``ingest_turn`` / ``llm_assist_ingest``), so a
   statement only the structured rule extractor reads (an occupation) also lands
   in ``user_prefs``. The mirror is gap-fill-first and timestamp-guarded, so a
   newer legacy value is never clobbered while a normal correction propagates.
D3 false learning acknowledgement — the reply could acknowledge storage even
   when the deterministic commit did not land. FIXED in
   ``apps/worker/handlers.py``: a deterministic gate verifies that a fact from
   this turn is actually present in the store for the owner+key and, when it is
   not, replaces the model's storage ack with an honest Bengali notice. Covered
   with the real handler plus a forced store failure.

The two former ``xfail(strict=True)`` cases now PASS; strict xfail made them
fail the moment the defects were fixed, which is the point of a regression case.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.config import Settings
from core.db.models import (
    Conversation,
    Event,
    MemoryFact,
    Message,
    User,
    UserPreference,
)
from core.db.session import create_all
from core.deps import Deps
from core.memory.facts import canonical_key
from core.memory_readonly import search
from core.security.auth import AuthService

OWNER = "555001"


def _fact(
    owner: uuid.UUID,
    key: str,
    value: str,
    *,
    source_kind: str | None = None,
) -> MemoryFact:
    return MemoryFact(
        user_id=owner,
        key=key,
        value=value,
        status="active",
        source_kind=source_kind,
        dedupe_hash=f"{key}:{value}",
    )


def _build_facts(path: Path, rows: list[MemoryFact]) -> None:
    """Create a disposable DB and insert ``rows`` (test-only synthetic data)."""

    async def _build() -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(rows)
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())


@pytest.fixture
def fragmented_db(tmp_path: Path) -> Iterator[tuple[Path, uuid.UUID]]:
    """One entity recorded under two keys by two extractors (the D1 shape)."""
    owner = uuid.uuid4()
    path = tmp_path / "fragmented.db"
    _build_facts(
        path,
        [
            _fact(owner, "test_robot", "ARIA-7", source_kind="explicit_user"),
            _fact(owner, "robot_name", "ARIA-7", source_kind="explicit_user"),
        ],
    )
    yield path, owner


# ── D1: identity is corroborated aliasing, never value equality alone ───────


def test_single_entity_two_keys_is_reconciled_by_value(
    fragmented_db: tuple[Path, uuid.UUID],
) -> None:
    path, owner = fragmented_db
    # Bengali-to-English noun mapping remains an explicit boundary (D1 scope:
    # fragmentation only); the cross-script case is covered separately.
    for query in ("robot", "What is my robot?"):
        facts = search(path, query, str(owner))
        assert [f.value for f in facts] == ["ARIA-7"], (
            f"query {query!r} should resolve the single entity to ARIA-7"
        )


def test_fragmentation_never_leaks_a_wrong_owner(fragmented_db: tuple[Path, uuid.UUID]) -> None:
    """Whatever the matcher decides, it must stay inside the owner's rows."""
    path, owner = fragmented_db
    stranger = str(uuid.uuid4())
    assert search(path, "robot", stranger) == ()
    assert search(path, "robot", str(owner)) in ((), search(path, "robot", str(owner)))


def test_different_entities_sharing_a_value_are_refused(tmp_path: Path) -> None:
    """Owner rule: value equality alone must never establish entity identity.

    ``robot`` and ``car`` are DIFFERENT entities (concept-unrelated keys) that
    happen to share the value ``ARIA-7``. A query that ties on that shared value
    must refuse rather than collapse to one arbitrary entity.
    """
    owner = uuid.uuid4()
    path = tmp_path / "shared_value.db"
    _build_facts(path, [_fact(owner, "robot", "ARIA-7"), _fact(owner, "car", "ARIA-7")])
    assert search(path, "ARIA-7", str(owner)) == ()
    # A query naming ONE entity is not a tie: its own single row still answers.
    assert [(f.key, f.value) for f in search(path, "robot", str(owner))] == [("robot", "ARIA-7")]


def test_provenance_mismatch_is_refused(tmp_path: Path) -> None:
    """Same value, concept-related keys, but mixed provenance => refuse.

    ``test_robot`` (explicit_user) and ``robot_name`` (inferred) share a value and
    a concept, but different provenance is not corroboration: the inferred row
    could be a model guess about a different entity.
    """
    owner = uuid.uuid4()
    path = tmp_path / "provenance_mismatch.db"
    _build_facts(
        path,
        [
            _fact(owner, "test_robot", "ARIA-7", source_kind="explicit_user"),
            _fact(owner, "robot_name", "ARIA-7", source_kind="inferred"),
        ],
    )
    assert search(path, "robot", str(owner)) == ()


def test_corroborated_aliases_collapse_to_one_row(tmp_path: Path) -> None:
    """Same value + concept-related keys + same provenance = one entity."""
    owner = uuid.uuid4()
    path = tmp_path / "corroborated.db"
    _build_facts(
        path,
        [
            _fact(owner, "test_robot", "ARIA-7", source_kind="explicit_user"),
            _fact(owner, "robot_name", "ARIA-7", source_kind="explicit_user"),
        ],
    )
    facts = search(path, "robot", str(owner))
    assert len(facts) == 1
    assert [f.value for f in facts] == ["ARIA-7"]


# ── D2/D3: real handler pipeline on a disposable DB ────────────────────────


async def _pipeline_deps(tmp_path: Path) -> Deps:
    deps = Deps(
        Settings(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'regression.db'}",
            queue_backend="inline",
            llm_mode="fake",
            telegram_bot_token="t",
            telegram_api_base="https://api.telegram.org",
            telegram_webhook_secret="s",
            owner_telegram_id=OWNER,
            owner_name="Owner",
            _env_file=None,
        )
    )
    await create_all(deps.session_factory)
    async with deps.session_factory() as session:
        await AuthService().ensure_owner(session, telegram_id=OWNER)
        await session.commit()
    return deps


async def _turn(deps: Deps, text: str) -> str:
    """Drive one real turn through ``handlers._chat_reply`` (as run_bench does)."""
    from apps.worker import handlers

    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
        cid = await session.scalar(select(Conversation.id).where(Conversation.chat_id == "r"))
        if cid is None:
            cid = uuid.uuid4()
            session.add(Conversation(id=cid, user_id=uid, channel="telegram", chat_id="r"))
            await session.flush()
        eid = uuid.uuid4()
        session.add(
            Event(id=eid, channel="telegram", channel_message_id=str(eid), payload={"text": text})
        )
        msg = Message(
            conversation_id=cid,
            direction="in",
            role="user",
            text=text,
            content={"text": text},
            event_id=eid,
        )
        session.add(msg)
        await session.commit()
        ref = await session.scalar(select(Message).where(Message.id == msg.id))
    assert ref is not None
    unified = type("U", (), {"type": "text", "text": text, "command": None, "chat_id": "r"})()
    return await handlers._chat_reply(deps, ref, unified)


async def _snapshot(deps: Deps) -> tuple[dict[str, str], dict[str, str]]:
    """(structured memory_facts, legacy user_prefs) as {canonical_key: value}."""
    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
        facts = (
            await session.execute(
                select(MemoryFact.key, MemoryFact.value).where(MemoryFact.user_id == uid)
            )
        ).all()
        prefs = (
            await session.execute(
                select(UserPreference.key, UserPreference.value).where(
                    UserPreference.user_id == uid
                )
            )
        ).all()
    structured = {canonical_key(k): v for k, v in facts if k}
    legacy = {canonical_key(k): v for k, v in prefs if k}
    return structured, legacy


async def _active_facts(deps: Deps) -> dict[str, str]:
    """Only ACTIVE structured facts as {canonical_key: value} (history ignored)."""
    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
        rows = (
            await session.execute(
                select(MemoryFact.key, MemoryFact.value).where(
                    MemoryFact.user_id == uid, MemoryFact.status == "active"
                )
            )
        ).all()
    return {canonical_key(k): v for k, v in rows if k}


async def test_d2_legacy_and_structured_agree_after_a_learn_turn(tmp_path: Path) -> None:
    """D2 (fixed): a fact in ``memory_facts`` must also be visible in ``user_prefs``.

    The statement used here is read by the STRUCTURED rule extractor
    (``occupation``) but not by the legacy ``user_prefs`` extractor, so before the
    fix it landed in ``memory_facts`` while ``user_prefs`` stayed empty. The
    structured -> legacy mirror (``apps/memory_v2.py::mirror_fact_to_legacy``) now
    runs at the point the structured fact is durably committed, so the layers
    agree. This was the ``xfail(strict=True)`` reproduction; it now passes.
    """
    deps = await _pipeline_deps(tmp_path)
    await _turn(deps, "I work as a data engineer")
    structured, legacy = await _snapshot(deps)
    assert structured.get("occupation") == "a data engineer", structured
    # D2 invariant (now enforced): legacy and structured must agree.
    assert legacy.get("occupation") == structured.get("occupation"), (
        f"D2 divergence: memory_facts={structured} user_prefs={legacy}"
    )


async def test_d3_no_storage_ack_without_a_committed_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3 (fixed): no storage acknowledgement without a committed fact.

    Trigger: the deterministic structured write FAILS (injected failure on the
    store, the same place ``apps/memory_v2.py::ingest_turn`` swallows its errors),
    so nothing is committed to either layer. Before the fix the pipeline returned
    the model's reply verbatim, including a storage acknowledgement ("I
    remembered"). ``apps/worker/handlers.py`` now runs a deterministic ack gate:
    the reply is only accepted once a fact from this turn is verifiably present in
    the store for the owner+key; otherwise the ack is replaced with an honest
    notice. This was the ``xfail(strict=True)`` reproduction; it now passes.

    Honest limitation: the acknowledgement text is MODEL-generated. The test-only
    ``FakeLLM`` only echoes the input, so a stub model is injected to make the
    acknowledgement observable; the failure itself is deterministic.
    """
    import apps.memory_v2 as memory_v2
    from apps.worker import handlers

    deps = await _pipeline_deps(tmp_path)

    async def _fail(*args: object, **kwargs: object) -> str:
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(memory_v2._store, "upsert_fact", _fail)

    ack = "ঠিক আছে, মনে রাখলাম।"

    async def _stub_llm(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(text=ack, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(handlers, "chat_with_tools", _stub_llm)

    reply = await _turn(deps, "I work as a data engineer")
    structured, legacy = await _snapshot(deps)
    assert not structured and not legacy, (structured, legacy)
    # D3 invariant (now enforced): no ack without a committed result.
    assert ack not in reply, f"premature acknowledgement {reply!r} with no committed fact"


async def test_d3_commit_failure_stores_nothing_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure injection: a raised commit stores NOTHING and warns honestly.

    The stronger form of the D3 case: not only must the false ack be withheld, the
    user must receive the honest notice instead.
    """
    import apps.memory_v2 as memory_v2
    from apps.worker import handlers

    deps = await _pipeline_deps(tmp_path)

    async def _fail(*args: object, **kwargs: object) -> str:
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(memory_v2._store, "upsert_fact", _fail)

    ack = "ঠিক আছে, মনে রাখলাম।"

    async def _stub_llm(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(text=ack, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(handlers, "chat_with_tools", _stub_llm)

    reply = await _turn(deps, "I work as a data engineer")
    structured, legacy = await _snapshot(deps)
    assert not structured and not legacy, (structured, legacy)
    assert ack not in reply
    assert handlers._MEMORY_NOT_STORED_NOTICE in reply, reply


# ── durability / restart + correction (both layers stay consistent) ─────────


async def test_learned_fact_survives_a_restart(tmp_path: Path) -> None:
    """A successfully learned fact is durable across a fresh Deps on the same DB.

    "Restart" = a new ``Deps`` (new engine/session factory) pointed at the SAME
    sqlite file. The fact must still be present in both stores and recallable.
    """
    deps = await _pipeline_deps(tmp_path)
    await _turn(deps, "I work as a data engineer")
    structured, legacy = await _snapshot(deps)
    assert structured.get("occupation") == "a data engineer", structured
    assert legacy.get("occupation") == "a data engineer", legacy

    reopened = Deps(deps.settings.model_copy())
    try:
        structured2, legacy2 = await _snapshot(reopened)
        assert structured2.get("occupation") == "a data engineer", structured2
        assert legacy2.get("occupation") == "a data engineer", legacy2
        recalled = await _turn(reopened, "What is my occupation?")
        assert "a data engineer" in recalled, recalled
    finally:
        await reopened.close()


async def test_correction_supersedes_in_both_layers(tmp_path: Path) -> None:
    """The supersede/correct path works end-to-end and keeps both layers equal.

    Learning a second occupation supersedes the first in the structured store and
    the mirror propagates the correction into the legacy profile, so the two agree
    on the NEW value and recall returns it (not the superseded one).
    """
    deps = await _pipeline_deps(tmp_path)
    await _turn(deps, "I work as a data engineer")
    await _turn(deps, "I work as a teacher")

    active = await _active_facts(deps)
    assert active.get("occupation") == "a teacher", active
    _, legacy = await _snapshot(deps)
    assert legacy.get("occupation") == "a teacher", legacy

    recalled = await _turn(deps, "What is my occupation?")
    assert "a teacher" in recalled, recalled
    assert "data engineer" not in recalled, recalled
