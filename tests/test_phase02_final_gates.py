"""Phase 02 final gate regressions for the defects confirmed in this round.

Each test corresponds to a demonstrated defect fixed during final verification:
- D1: LLM-assisted facts were marked explicit -> could clobber a newer correction.
- D2: a bare "I" triggered an embedding call on unrelated questions.
- D3: exact structured recall still invoked an embedding.
- D4: background indexing could recreate a vector for a forgotten fact.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import select

from core.config import Settings
from core.db.models import User
from core.db.session import create_all
from core.deps import Deps
from core.memory.facts import EXPLICIT_USER, INFERRED, Fact
from core.memory.llm_extraction import parse_extraction_json
from core.memory.retrieval import RetrievalPolicy, build_default_retriever, build_default_store
from core.security.auth import AuthService

OWNER = "555001"


class _CountingSem:
    """Semantic provider that counts embedding calls."""

    name = "counting-sem"
    dim = 4
    is_semantic = True
    model_id = "counting-sem"

    def __init__(self) -> None:
        self.calls = 0

    @property
    def available(self) -> bool:
        return True

    async def ensure_available(self) -> bool:
        return True

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


class _SlowSem(_CountingSem):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        import asyncio

        await asyncio.sleep(5)
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


async def _deps(tmp_path: Path) -> Deps:
    deps = Deps(
        Settings(
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'gate.db'}",
            queue_backend="inline",
            llm_mode="fake",
            telegram_bot_token="t",
            telegram_api_base="https://api.telegram.org",
            telegram_webhook_secret="s",
            owner_telegram_id=OWNER,
            _env_file=None,
        )
    )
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


# ── D1: LLM facts are inferred, never able to clobber an explicit value ─────


def test_llm_extracted_facts_are_marked_inferred() -> None:
    facts = parse_extraction_json(
        '{"facts":[{"key":"city","value":"Malaysia","confidence":0.9}]}',
        "ami malaysia te thaki",
    )
    assert facts and all(f.source_kind == INFERRED for f in facts)


async def test_delayed_llm_fact_cannot_overwrite_explicit_correction(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="occupation", value="data engineer"))
        await session.commit()
        fact = parse_extraction_json(
            '{"facts":[{"key":"occupation","value":"hallucinated","confidence":0.9}]}',
            "ami ekhon data engineer",
        )[0]
        outcome = await store.upsert_fact(
            session,
            uid,
            Fact(
                key=fact.key,
                value=fact.value,
                source_kind=fact.source_kind,
                confidence=fact.confidence,
            ),
        )
        await session.commit()
        active = await store.active_facts(session, uid, key="occupation")
    assert outcome == "conflict"
    assert [f.value for f in active] == ["data engineer"]


async def test_inferred_fact_cannot_resurrect_forgotten_key(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        await store.forget(session, uid, "city")
        await session.commit()
        outcome = await store.upsert_fact(
            session, uid, Fact(key="city", value="Kolkata", source_kind=INFERRED)
        )
        await session.commit()
        active = await store.active_facts(session, uid, key="city")
    assert outcome == "conflict"
    assert active == []


# ── D2/D3/D4: adaptive retrieval policy ───────────────────────────────────


@pytest.mark.parametrize("query", ["এখন কয়টা বাজে?", "123 * 456 কত?", "আজকে কী বার?"])
async def test_deterministic_requests_never_embed(tmp_path: Path, query: str) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    sem = _CountingSem()
    retriever = build_default_retriever(
        embeddings=sem, policy=RetrievalPolicy(interactive_budget_ms=800)
    )
    async with deps.session_factory() as session:
        result = await retriever.retrieve(session, uid, query)
    assert sem.calls == 0
    assert result.degraded_reason == "deterministic_tool_request"


@pytest.mark.parametrize(
    "query", ["what should I eat for dinner tonight", "ট্রেন কখন ছাড়ে", "explain gravity"]
)
async def test_unrelated_requests_do_not_embed(tmp_path: Path, query: str) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    sem = _CountingSem()
    retriever = build_default_retriever(
        embeddings=sem, policy=RetrievalPolicy(interactive_budget_ms=800)
    )
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        result = await retriever.retrieve(session, uid, query)
    assert sem.calls == 0, query
    assert result.degraded_reason in {"no_memory_signal", "exact_structured_match"}


async def test_exact_structured_recall_skips_embedding(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    sem = _CountingSem()
    retriever = build_default_retriever(
        embeddings=sem, policy=RetrievalPolicy(interactive_budget_ms=800)
    )
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        result = await retriever.retrieve(session, uid, "what is my city?")
    assert sem.calls == 0
    assert result.degraded_reason == "exact_structured_match"
    assert any(i.key == "city" for i in result.items)


async def test_budget_overrun_degrades_to_keyword(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    retriever = build_default_retriever(
        embeddings=_SlowSem(), policy=RetrievalPolicy(interactive_budget_ms=200)
    )
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="favorite_food", value="biryani"))
        await session.commit()
        result = await retriever.retrieve(session, uid, "which dish do I adore")
    assert result.mode == "keyword+structured"
    assert result.degraded_reason == "interactive_budget_exceeded"


async def test_semantic_disabled_policy_never_embeds(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    sem = _CountingSem()
    retriever = build_default_retriever(
        embeddings=sem, policy=RetrievalPolicy(semantic_enabled=False)
    )
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        result = await retriever.retrieve(session, uid, "where do I live")
    assert sem.calls == 0
    assert result.degraded_reason == "disabled"


# ── D4: indexing cannot recreate a vector for a forgotten fact ─────────────


async def test_index_user_skips_targets_invalidated_mid_flight(tmp_path: Path) -> None:
    """A fact forgotten while embeddings are in flight gets no fresh vector."""
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()

    class _ForgetDuringEmbed(_CountingSem):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            # Simulate a correction/forgetting landing during the network call.
            async with deps.session_factory() as inner:
                await store.forget(inner, uid, "city")
                await inner.commit()
            return await super().embed(texts)

    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()

    import apps.memory_v2 as m2

    original = m2._embeddings
    m2._embeddings = _ForgetDuringEmbed()
    try:
        async with deps.session_factory() as session:
            await m2.index_user(session, uid)
            await session.commit()
            vectors = await store.load_vectors(session, uid, m2._embeddings.model_id, "fact")
    finally:
        m2._embeddings = original
    assert vectors == {}  # invalidated target was NOT re-embedded


def test_explicit_and_inferred_constants_exist() -> None:
    assert EXPLICIT_USER != INFERRED


# ── Release-blocking defect: stale structured value after a source rollback ──


async def test_legacy_correction_wins_over_stale_structured_value(tmp_path: Path) -> None:
    """Demonstrated rollback/roll-forward defect.

    If the OLD build corrects a key in ``user_prefs`` while Phase 02 is rolled
    back, the stale ``memory_facts`` row must not be resurrected on roll-forward.
    The legacy profile is authoritative for keys it holds.
    """
    from apps.memory_v2 import recall as vm2_recall
    from core.db.models import UserPreference

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="codename", value="STALE-P2"))
        await session.commit()
    # Simulate the OLD build correcting the legacy profile (no Phase 02 mirror).
    async with deps.session_factory() as session:
        session.add(UserPreference(user_id=uid, key="codename", value="NEW-LEGACY"))
        await session.commit()
    async with deps.session_factory() as session:
        result = await vm2_recall(session, uid, "what is my codename?")
    values = [i.value for i in result.items]
    assert "STALE-P2" not in values, values


async def test_legacy_authority_does_not_hide_phase02_only_keys(tmp_path: Path) -> None:
    """A key the legacy profile does NOT hold is still served by Phase 02."""
    from apps.memory_v2 import recall as vm2_recall

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="project", value="ORION-P2"))
        await session.commit()
    async with deps.session_factory() as session:
        result = await vm2_recall(session, uid, "what is my project?")
    assert any(i.value == "ORION-P2" for i in result.items)
