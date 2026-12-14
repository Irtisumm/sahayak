"""Phase 02B regression suite: semantic retrieval, LLM-assisted extraction,
vector invalidation, reindexing, provider outage, legacy/new consistency.

Offline by design: embeddings and the LLM are replaced by deterministic fakes, so
these tests never touch Ollama and never flake on model availability.
"""

from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.config import Settings
from core.db.models import MemoryEmbedding, User
from core.db.session import build_engine, create_all
from core.deps import Deps
from core.memory.embeddings import LexicalHashingEmbeddingProvider, NullEmbeddingProvider
from core.memory.extraction import build_default_extractor
from core.memory.facts import Fact
from core.memory.llm_extraction import (
    LLMAssistedExtractor,
    extract_with_llm,
    parse_extraction_json,
    wants_llm_pass,
)
from core.memory.retrieval import build_default_retriever, build_default_store
from core.security.auth import AuthService

OWNER = "555001"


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


async def _deps(tmp_path: Path) -> Deps:
    deps = Deps(_settings(tmp_path / "p2b.db"))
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


class _StubLLM:
    """Deterministic LLM double; records calls so we can assert the gate."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    async def complete(self, alias: Any, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        self.calls += 1
        from core.models.llm_router import LLMResult

        return LLMResult(
            text=self.reply, model="stub", input_tokens=0, output_tokens=0, latency_ms=0
        )


class _FailingLLM:
    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("model unavailable")


def _unit_vector(text: str, dim: int = 1024) -> list[float]:
    """Deterministic fake embedding: hashes the text into a fixed direction.

    Same text -> same vector; it is enough to prove the pipeline stores, loads and
    uses vectors without pretending to be a real semantic model.
    """
    vec = [0.0] * dim
    for tok in text.lower().split():
        vec[hash(tok) % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


# ── vector generation, storage and semantic retrieval ──────────────────────


async def test_vectors_are_generated_stored_and_loaded(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        facts = await store.active_facts(session, uid)
        vec = _unit_vector("city Dhaka")
        await store.store_embedding(session, uid, "fact", int(facts[0].id), "fake-model", vec)
        await session.commit()
        loaded = await store.load_vectors(session, uid, "fake-model", "fact")
    assert len(loaded) == 1
    assert len(next(iter(loaded.values()))) == 1024


async def test_unknown_model_vectors_are_ignored(tmp_path: Path) -> None:
    """A model change must not mix dimensions: stale vectors are simply unseen."""
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        fact_id = (await store.active_facts(session, uid))[0].id
        await store.store_embedding(session, uid, "fact", int(fact_id), "old-model", [0.0] * 8)
        await session.commit()
        stale = await store.load_vectors(session, uid, "old-model", "fact")
        fresh = await store.load_vectors(session, uid, "new-model", "fact")
    assert len(stale) == 1 and len(fresh) == 0


async def test_vector_invalidated_on_forget_and_on_correction(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        first = (await store.active_facts(session, uid))[0]
        await store.store_embedding(session, uid, "fact", int(first.id), "m", [0.1] * 4)
        await session.commit()
        # Correction supersedes the old row -> its vector must go.
        await store.upsert_fact(session, uid, Fact(key="city", value="Sylhet"))
        await session.commit()
        after_correction = await store.load_vectors(session, uid, "m", "fact")
        # Forgetting the active value invalidates its vector too.
        current = (await store.active_facts(session, uid))[0]
        await store.store_embedding(session, uid, "fact", int(current.id), "m", [0.2] * 4)
        await session.commit()
        assert len(await store.load_vectors(session, uid, "m", "fact")) == 1
        await store.forget(session, uid, "city")
        await session.commit()
        after_forget = await store.load_vectors(session, uid, "m", "fact")
    assert after_correction == {}
    assert after_forget == {}


async def test_semantic_only_match_is_retrieved(tmp_path: Path) -> None:
    """A paraphrase with no key-token overlap is found via its vector."""

    class _FakeSemantic:
        name = "fake-sem"
        dim = 8
        is_semantic = True
        model_id = "fake-sem"

        @property
        def available(self) -> bool:
            return True

        async def ensure_available(self) -> bool:
            return True

        async def embed(self, texts: list[str]) -> list[list[float]]:
            # "what do I do for a living" and "city Dhaka" share a direction by construction ("liv").
            out = []
            for text in texts:
                low = text.lower()
                if "liv" in low or "city" in low:
                    out.append([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
                else:
                    out.append([0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
            return out

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    emb = _FakeSemantic()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        fact_id = (await store.active_facts(session, uid))[0].id
        vectors = await emb.embed(["city Dhaka"])
        await store.store_embedding(session, uid, "fact", int(fact_id), emb.model_id, vectors[0])
        await session.commit()
        result = await build_default_retriever(embeddings=emb).retrieve(
            session, uid, "what do I do for a living"
        )
    assert result.mode == "hybrid+semantic"
    assert result.degraded is False
    assert any(i.key == "city" for i in result.items)
    assert result.semantic_vectors_used >= 1


# ── degraded mode / provider outage ────────────────────────────────────────


async def test_null_provider_reports_degraded_keyword_mode(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        result = await build_default_retriever(embeddings=NullEmbeddingProvider()).retrieve(
            session, uid, "what is my city?"
        )
    assert result.degraded is True
    assert result.mode == "keyword+structured"
    assert result.semantic_vectors_used == 0
    assert any(i.key == "city" for i in result.items)  # keyword path still works


async def test_lexical_provider_is_not_labelled_semantic(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    async with deps.session_factory() as session:
        await store_seed(session, uid)
        await session.commit()
        result = await build_default_retriever(
            embeddings=LexicalHashingEmbeddingProvider(dim=64)
        ).retrieve(session, uid, "what is my city?")
    assert result.semantic_available is False
    assert result.mode == "keyword+structured"


async def store_seed(session: Any, uid: object) -> None:
    await build_default_store().upsert_fact(session, uid, Fact(key="city", value="Dhaka"))


async def test_embedding_failure_degrades_gracefully(tmp_path: Path) -> None:
    class _Broken:
        name = "broken"
        dim = 8
        is_semantic = True
        model_id = "broken"

        @property
        def available(self) -> bool:
            return True

        async def ensure_available(self) -> bool:
            return True

        async def embed(self, texts: list[str]) -> None:
            return None  # simulates a timeout / unreachable model

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    async with deps.session_factory() as session:
        await store_seed(session, uid)
        await session.commit()
        result = await build_default_retriever(embeddings=_Broken()).retrieve(
            session, uid, "what is my city?"
        )
    assert result.semantic_vectors_used == 0
    assert any(i.key == "city" for i in result.items)  # honest keyword fallback


# ── LLM-assisted extraction (Romanized Bengali) ────────────────────────────


ROMANIZED = {
    "ami malaysia te thaki": ("city", "Malaysia"),
    "amar pochonder khabar biryani": ("favorite_food", "biryani"),
    "amar project er nam Orion": ("project", "Orion"),
    "ami ekhon Python shikhchi": ("language", "Python"),
}


async def test_rule_extractor_handles_banglish_name_statements() -> None:
    """The rules gained a bounded Banglish "<entity> (er) nam <value>" pattern.

    It is generic (any entity), so the name form no longer depends on the LLM,
    while other Romanized phrasings still do.
    """
    rules = build_default_extractor()
    facts = await rules.extract("amar project er nam Orion")
    assert [(f.key, f.value) for f in facts] == [("project", "Orion")]
    for text in (
        "ami malaysia te thaki",
        "amar pochonder khabar biryani",
        "ami ekhon Python shikhchi",
    ):
        assert await rules.extract(text) == [], text


@pytest.mark.parametrize("text", list(ROMANIZED))
async def test_llm_assisted_extracts_romanized(text: str) -> None:
    key, value = ROMANIZED[text]
    reply = f'{{"facts":[{{"key":"{key}","value":"{value}","confidence":0.7}}]}}'
    facts = await extract_with_llm(_StubLLM(reply), text)
    assert [(f.key, f.value) for f in facts] == [(key, value)]
    assert facts[0].confidence <= 0.75  # model facts are never treated as certain


async def test_llm_extractor_uses_rules_first_and_skips_model() -> None:
    stub = _StubLLM('{"facts":[]}')
    extractor = LLMAssistedExtractor(stub)
    facts = await extractor.extract("My name is Jahid")
    assert [(f.key, f.value) for f in facts] == [("name", "Jahid")]
    assert stub.calls == 0  # rules succeeded -> no model call


@pytest.mark.parametrize(
    "text",
    [
        "what is my city?",
        "If I lived in Malaysia",
        'He said "ami malaysia te thaki"',
        "123 * 456 কত?",
    ],
)
def test_llm_gate_refuses_non_statements(text: str) -> None:
    assert wants_llm_pass(text, []) is False


async def test_llm_unavailable_falls_back_honestly() -> None:
    assert await extract_with_llm(_FailingLLM(), "ami malaysia te thaki") == []


@pytest.mark.parametrize(
    ("raw", "source"),
    [
        ("not json", "ami malaysia te thaki"),
        ('{"facts":[{"key":"city","value":"Malaysia"}]} trailing prose', "ami malaysia te thaki"),
        ('{"facts":[{"key":"password","value":"hunter2"}]}', "my password is hunter2"),
        ('{"facts":[{"key":"city","value":"Malaysia"}]}', "what is my city?"),
        ('{"nope":[]}', "ami malaysia te thaki"),
        ("", "ami malaysia te thaki"),
        ('{"facts":"nope"}', "ami malaysia te thaki"),
    ],
)
def test_hostile_model_replies_fail_closed(raw: str, source: str) -> None:
    assert parse_extraction_json(raw, source) == []


# ── legacy/new consistency (defect A1) ─────────────────────────────────────


async def test_legacy_pref_write_is_mirrored_and_agrees(tmp_path: Path) -> None:
    from apps.memory import extract_preferences, load_preferences, save_preferences

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        learned = extract_preferences("My codename is Nilpakhi-729")
        await save_preferences(session, uid, learned, source_text="My codename is Nilpakhi-729")
        await session.commit()
        legacy = await load_preferences(session, uid)
        facts = await store.active_facts(session, uid)
    fact_map = {f.key: f.value for f in facts}
    assert legacy.get("codename") == "Nilpakhi-729"
    assert fact_map.get("codename") == "Nilpakhi-729"  # no divergence


async def test_legacy_and_new_agree_after_correction(tmp_path: Path) -> None:
    from apps.memory import extract_preferences, load_preferences, save_preferences

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        for text in ["My codename is A-1", "My codename is B-2"]:
            await save_preferences(session, uid, extract_preferences(text), source_text=text)
        await session.commit()
        legacy = await load_preferences(session, uid)
        facts = await store.active_facts(session, uid, key="codename")
    assert legacy.get("codename") == "B-2"
    assert [f.value for f in facts] == ["B-2"]  # one authoritative active value


# ── credential filtering across representations (defect A2) ────────────────


async def test_chunks_refuse_credentials_and_context_filters_them(tmp_path: Path) -> None:
    from apps.bridge import assemble_context_block
    from apps.memory import add_memory_chunk, retrieve_chunks

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    secret_text = "my password is hunter2 and token is sk-abcdefghijklmnopqrst01"
    async with deps.session_factory() as session:
        await add_memory_chunk(session, uid, secret_text)
        await session.commit()
        chunks = await retrieve_chunks(session, uid, "password token")
        context = await assemble_context_block(
            session, uid, {}, "what is my password?", [{"role": "user", "content": secret_text}]
        )
    assert chunks == []
    assert "hunter2" not in context


# ── pruning must not discard important facts (defect A3) ───────────────────


async def test_pruning_never_drops_explicit_high_confidence_facts(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    store.max_facts = 2
    async with deps.session_factory() as session:
        for i in range(5):
            await store.upsert_fact(session, uid, Fact(key=f"k{i}", value=f"v{i}", confidence=0.95))
        await session.commit()
        remaining = await store.active_facts(session, uid)
    assert len(remaining) == 5  # cap exceeded on purpose, nothing important lost


# ── persistence and concurrency ────────────────────────────────────────────


async def test_vectors_persist_across_restart(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        fact_id = (await store.active_facts(session, uid))[0].id
        await store.store_embedding(session, uid, "fact", int(fact_id), "m", [0.5] * 4)
        await session.commit()
    await deps.session_factory.kw["bind"].dispose()

    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'p2b.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        vectors = await store.load_vectors(session, uid, "m", "fact")
        stored = await session.scalar(select(MemoryEmbedding.id))
    await engine.dispose()
    assert vectors and stored is not None


async def test_reindex_overwrites_vector_for_same_model(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="city", value="Dhaka"))
        await session.commit()
        fact_id = (await store.active_facts(session, uid))[0].id
        await store.store_embedding(session, uid, "fact", int(fact_id), "m", [0.1] * 4)
        await store.store_embedding(session, uid, "fact", int(fact_id), "m", [0.9] * 4)
        await session.commit()
        count = (await session.execute(select(MemoryEmbedding))).scalars().all()
        vectors = await store.load_vectors(session, uid, "m", "fact")
    assert len(count) == 1  # upsert, not duplicate
    assert vectors[int(fact_id)][0] == 0.9
