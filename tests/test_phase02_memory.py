"""Phase 02 — intelligent memory regression suite.

Covers the owner-required categories: multilingual learning/recall, mixed
language, persistence, correction/supersession, forgetting/relearning,
anti-resurrection, negation/quotation/hypotheticals, conflicting + uncertain
facts, hybrid retrieval relevance, provenance, user isolation, concurrent
writes, migration idempotency, degraded embedding mode, and secret handling.

All databases are disposable temp files; identities are synthetic.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.config import Settings
from core.db.models import Conversation, Event, Message, User
from core.db.session import build_engine, create_all
from core.deps import Deps
from core.memory.embeddings import (
    LexicalHashingEmbeddingProvider,
    NullEmbeddingProvider,
    build_default_embedding_provider,
)
from core.memory.extraction import build_default_extractor, classify_statement
from core.memory.facts import Fact, canonical_key, contains_secret, detect_language
from core.memory.retrieval import build_default_retriever, build_default_store
from core.security.auth import AuthService

OWNER = "555001"
OTHER = "555002"


def _settings(db: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token="t",
        telegram_api_base="https://api.telegram.org",
        telegram_webhook_secret="s",
        owner_telegram_id=OWNER,
        _env_file=None,
    )


async def _deps(tmp_path: Path, name: str = "p2.db") -> Deps:
    settings = _settings(tmp_path / name)
    deps = Deps(settings)
    await create_all(deps.session_factory)
    async with deps.session_factory() as session:
        await AuthService().ensure_owner(session, telegram_id=OWNER)
        await session.commit()
    return deps


async def _uid(deps: Deps) -> uuid.UUID:
    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
    assert uid is not None
    return cast("uuid.UUID", uid)


# ── 1. Arbitrary Bengali and English fact learning ─────────────────────────


@pytest.mark.parametrize(
    ("text", "key", "value"),
    [
        ("My name is Jahid", "name", "Jahid"),
        ("আমার নাম জাহিদ", "name", "জাহিদ"),
        ("My favorite food is biryani", "favorite_food", "biryani"),
        ("আমার শহর ঢাকা", "city", "ঢাকা"),
        ("I work as a data engineer", "occupation", "a data engineer"),
        ("আমার প্রিয় রঙ নীল", "favorite_color", "নীল"),
    ],
)
async def test_arbitrary_bilingual_fact_learning(text: str, key: str, value: str) -> None:
    facts = await build_default_extractor().extract(text)
    found = {(f.key, f.value) for f in facts}
    assert (key, value) in found, found


# ── 2 & 3. Cross-language recall and mixed-language facts ───────────────────


async def test_cross_language_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    retriever = build_default_retriever()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="ঢাকা", language="bn"))
        await session.commit()
        # Asked in English, learned in Bengali -> same canonical concept.
        result = await retriever.retrieve(session, uid, "what is my city?")
    assert any(i.key == "city" and i.value == "ঢাকা" for i in result.items)


async def test_mixed_language_statement_is_detected() -> None:
    text = "আমার name Jahid"
    assert detect_language(text) == "mixed"
    facts = await build_default_extractor().extract(text)
    assert any(f.key == "name" and f.language == "mixed" for f in facts)


# ── 4. Persistence after restart (disposable environment) ──────────────────


async def test_facts_persist_across_engine_restart(tmp_path: Path) -> None:
    db = tmp_path / "persist.db"
    deps = await _deps(tmp_path, "persist.db")
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="name", value="Jahid"))
        await session.commit()
    await deps.session_factory.kw["bind"].dispose()

    # Re-open the SAME file with a fresh engine (simulated restart).
    engine = build_engine(f"sqlite+aiosqlite:///{db}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        facts = await store.active_facts(session, uid)
        assert any(f.key == "name" and f.value == "Jahid" for f in facts)
    await engine.dispose()


# ── 5. Correction and supersession ─────────────────────────────────────────


async def test_correction_supersedes_and_keeps_one_active(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        assert await store.upsert_fact(session, uid, Fact(key="name", value="A")) == "created"
        assert await store.upsert_fact(session, uid, Fact(key="name", value="A")) == "duplicate"
        assert await store.upsert_fact(session, uid, Fact(key="name", value="B")) == "superseded"
        await session.commit()
        active = await store.active_facts(session, uid, key="name")
    assert len(active) == 1
    assert active[0].value == "B"


# ── 6 & 7. Forgetting, relearning, no resurrection ─────────────────────────


async def test_forget_and_relearn_and_no_resurrection(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    retriever = build_default_retriever()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="name", value="Jahid"))
        await session.commit()
        assert await store.forget(session, uid, "name") == 1
        await session.commit()
        after = await retriever.retrieve(session, uid, "what is my name?")
        assert [i for i in after.items if i.key == "name"] == []  # not resurrected

        # Inference may NOT resurrect a forgotten key.
        assert (
            await store.upsert_fact(
                session, uid, Fact(key="name", value="X", source_kind="inferred")
            )
            == "conflict"
        )
        await session.commit()

        # An explicit statement IS relearning.
        assert await store.upsert_fact(session, uid, Fact(key="name", value="Jahid")) == "created"
        await session.commit()
        again = await retriever.retrieve(session, uid, "what is my name?")
        assert any(i.key == "name" and i.value == "Jahid" for i in again.items)


async def test_forgotten_key_never_returns_through_recent_or_chunks(tmp_path: Path) -> None:
    """Phase 01B lifecycle + Phase 02 store agree: the key stays suppressed."""
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    extractor = build_default_extractor()
    async with deps.session_factory() as session:
        from apps.bridge import assemble_context_block
        from apps.memory import add_memory_chunk, forget_fact

        facts = await extractor.extract("My codename is Nilpakhi-729")
        store = build_default_store()
        for f in facts:
            await store.upsert_fact(session, uid, Fact(key=f.key, value=f.value))
        await add_memory_chunk(session, uid, "the codename was Nilpakhi-729")
        await session.commit()

        await forget_fact(session, uid, "codename")
        await session.commit()

        recent = [{"role": "user", "content": "My codename is Nilpakhi-729"}]
        context = await assemble_context_block(session, uid, {}, "what is my codename?", recent)
    assert "Nilpakhi-729" not in context


# ── 8. Negation, quotation, hypotheticals ──────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("My name is not Jahid", "negated"),
        ("I never lived in Dhaka", "negated"),
        ('He said "my name is Jahid"', "quoted"),
        ("If my name were Jahid", "hypothetical"),
        ("What is my name?", "question"),
        ("My brother's name is Karim", "third_party"),
        ("আমার নাম জাহিদ", "statement"),
        ("My name is Jahid", "statement"),
    ],
)
def test_statement_classification(text: str, expected: str) -> None:
    assert classify_statement(text) == expected


async def test_non_statements_yield_no_facts() -> None:
    extractor = build_default_extractor()
    for text in [
        "What is my name?",
        "If my name were Jahid",
        'He said "my name is Jahid"',
        "My name is not Jahid",
        "My brother's name is Karim",
        "আমার নাম কী?",
    ]:
        assert await extractor.extract(text) == [], text


# ── 9. Conflicting and uncertain facts ─────────────────────────────────────


async def test_uncertain_inference_never_overwrites_explicit(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        outcome = await store.upsert_fact(
            session,
            uid,
            Fact(key="city", value="Chattogram", source_kind="inferred", confidence=0.4),
        )
        await session.commit()
        active = await store.active_facts(session, uid, key="city")
    assert outcome == "conflict"
    assert [f.value for f in active] == ["Dhaka"]  # explicit value preserved


# ── 10. Hybrid retrieval relevance ─────────────────────────────────────────


async def test_retrieval_ranks_relevant_above_irrelevant(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    retriever = build_default_retriever()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await store.upsert_fact(session, uid, Fact(key="favorite_food", value="biryani"))
        await session.commit()
        result = await retriever.retrieve(session, uid, "what is my city?")
    assert result.items
    assert result.items[0].key == "city"
    assert all(i.key != "favorite_food" for i in result.items)  # no spurious match


# ── 11. Provenance accuracy ────────────────────────────────────────────────


async def test_provenance_is_recorded_and_rendered(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    retriever = build_default_retriever()
    async with deps.session_factory() as session:
        await store.upsert_fact(
            session,
            uid,
            Fact(key="name", value="Jahid", source_text="My name is Jahid"),
            source_message_id=42,
        )
        await session.commit()
        result = await retriever.retrieve(session, uid, "what is my name?")
    item = next(i for i in result.items if i.key == "name")
    assert item.source_message_id == 42
    assert item.source_text is not None and "My name is Jahid" in item.source_text
    assert "Jahid" in result.render()


# ── 12. Memory isolation between users ─────────────────────────────────────


async def test_memory_is_isolated_between_users(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    store = build_default_store()
    async with deps.session_factory() as session:
        owner = await session.scalar(select(User.id))
        assert owner is not None
        other_user = User(display_name="Other", role="member")
        session.add(other_user)
        await session.flush()
        other_id = other_user.id
        await store.upsert_fact(session, owner, Fact(key="name", value="Owner-name"))
        await store.upsert_fact(session, other_id, Fact(key="name", value="Other-name"))
        await session.commit()
        owner_facts = await store.active_facts(session, owner, key="name")
        other_facts = await store.active_facts(session, other_id, key="name")
    assert [f.value for f in owner_facts] == ["Owner-name"]
    assert [f.value for f in other_facts] == ["Other-name"]


# ── 13. Concurrent memory writes ───────────────────────────────────────────


async def test_concurrent_writes_are_consistent(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()

    async def write(value: str) -> str:
        async with deps.session_factory() as session:
            outcome = await store.upsert_fact(session, uid, Fact(key="city", value=value))
            await session.commit()
            return outcome

    results = await asyncio.gather(*(write(f"City-{i}") for i in range(5)))
    async with deps.session_factory() as session:
        active = await store.active_facts(session, uid, key="city")
    # Exactly ONE active value survives; no crash, no duplicate active rows.
    assert len(active) == 1
    assert all(r in {"created", "superseded", "duplicate"} for r in results)


# ── 14. Migration / schema idempotency ─────────────────────────────────────


async def test_create_all_is_idempotent_and_tables_exist(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await create_all(deps.session_factory)  # second run must be a no-op
    async with deps.session_factory() as session:
        from sqlalchemy import text

        rows = (
            await session.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            )
        ).all()
    names = {r[0] for r in rows}
    assert {"memory_facts", "memory_episodes"} <= names
    cols = {r[1] for r in await _pragma_cols(deps, "memory_facts")}
    assert {"key", "value", "status", "confidence", "dedupe_hash", "source_message_id"} <= cols


async def _pragma_cols(deps: Deps, table: str) -> list[tuple]:
    async with deps.session_factory() as session:
        from sqlalchemy import text

        return list((await session.execute(text(f"PRAGMA table_info({table})"))).all())


# ── 15. Missing embedding provider / degraded mode ─────────────────────────


async def test_degraded_mode_is_reported_honestly(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        result = await build_default_retriever().retrieve(session, uid, "what is my city?")
    assert result.semantic_available is False
    assert result.degraded is True
    assert result.mode == "keyword+structured"
    assert "semantic search unavailable" in result.render()


async def test_lexical_provider_is_not_labelled_semantic() -> None:
    provider = LexicalHashingEmbeddingProvider(dim=32)
    assert provider.is_semantic is False
    assert provider.available is True
    vectors = await provider.embed(["hello world"])
    assert vectors is not None and len(vectors[0]) == 32
    assert NullEmbeddingProvider().available is False
    assert build_default_embedding_provider().available is False


# ── 16. Secret and sensitive-data handling ─────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "my password is hunter2",
        "my api key is sk-abcdefghijklmnopqrstuvwxyz01",
        "টোকেন 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        "my pin is 4417",
    ],
)
async def test_secrets_are_never_extracted_or_stored(tmp_path: Path, text: str) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    assert contains_secret(text)
    assert await build_default_extractor().extract(text) == []
    async with deps.session_factory() as session:
        outcome = await store.upsert_fact(session, uid, Fact(key="secret_thing", value="hunter2"))
        await session.commit()
        active = await store.active_facts(session, uid)
    assert outcome == "refused_secret"
    assert active == []


async def test_credential_shaped_episode_is_not_stored(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        stored = await store.record_episode(
            session, uid, "event", "the password is hunter2 and the token is sk-abcdefghijklmnop01"
        )
        await session.commit()
    assert stored is False


# ── 17. Existing behaviour regression (Phase 01B guarantees) ───────────────


async def test_clock_and_calculator_routing_still_deterministic() -> None:
    from apps.bridge import deterministic_local_answer
    from core.tools.registry import build_default_registry

    reg = build_default_registry("Asia/Dhaka")
    clock = await deterministic_local_answer("এখন কয়টা বাজে?", reg)
    assert clock is not None and "সময়:" in clock
    calc = await deterministic_local_answer("123 * 456 কত?", reg)
    assert calc == "[calculator] ফলাফল: 56088"


async def test_end_to_end_learning_then_recall_through_handler(tmp_path: Path) -> None:
    """A statement ingested by the pipeline is recallable afterwards."""

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    from apps.memory_v2 import ingest_turn
    from tests.conftest import bootstrap_owner

    await bootstrap_owner(deps)
    async with deps.session_factory() as session:
        conversation = Conversation(channel="telegram", chat_id="x", user_id=uid)
        session.add(conversation)
        await session.flush()
        event = Event(channel="telegram", channel_message_id=str(uuid.uuid4()), payload={})
        session.add(event)
        await session.flush()
        inbound = Message(
            conversation_id=conversation.id,
            direction="in",
            role="user",
            text="My codename is Nilpakhi-729",
            content={"text": "My codename is Nilpakhi-729"},
            event_id=event.id,
        )
        session.add(inbound)
        await session.commit()
        msg_id = inbound.id
        await ingest_turn(session, uid, "My codename is Nilpakhi-729", source_message_id=msg_id)
        await session.commit()
        from apps.memory import find_fact_answer

        answer = await find_fact_answer(session, uid, "what is my codename?")
    assert answer is not None and "Nilpakhi-729" in answer
    assert canonical_key("codename") == "codename"
