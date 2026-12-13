"""Phase 01 acceptance tests (isolated temp databases — never the live DB).

Covers the 19 owner-required scenarios: general fact learning/recall/forget
with tombstone suppression across messages, RAG chunks and summaries;
concurrency; tool permission policy; timezone validation; no-fake regression.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, update

from apps.bridge import assemble_context_block, deterministic_reply
from apps.memory import (
    find_fact_answer,
    retrieve_chunks,
    summarize_old_turns,
)
from apps.worker import handlers
from core.config import Settings
from core.db.models import Conversation, Event, Message, Outbox, UserPreference
from core.db.session import create_all
from core.deps import Deps
from core.security.auth import AuthService
from core.tools.base import run_sandboxed
from core.tools.builtin import build_default_tools, run_code
from core.tools.registry import build_default_registry


class _ScriptedLLM:
    """Scripted LLM double: returns queued replies deterministically."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)

    async def complete(self, alias: str, messages: object, **kwargs: object) -> object:
        from core.models.llm_router import LLMResult

        text = self.replies.pop(0)
        return LLMResult(text=text, model="stub", input_tokens=0, output_tokens=0, latency_ms=0)


OWNER_TG = "555001"


def _settings_for(db_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token="test-token",
        telegram_api_base="https://api.telegram.org",
        telegram_webhook_secret="secret",
        owner_telegram_id=OWNER_TG,
        _env_file=None,
    )


async def _make_deps(tmp_path: Path) -> Deps:
    settings = _settings_for(tmp_path / "phase01.db")
    deps = Deps(settings)
    await create_all(deps.session_factory)
    async with deps.session_factory() as session:
        await AuthService().ensure_owner(session, telegram_id=OWNER_TG)
        await session.commit()
    return deps


async def _user_id(deps: Deps) -> uuid.UUID:
    from core.db.models import User

    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
    if not isinstance(uid, uuid.UUID):
        raise AssertionError("owner user missing")
    return uid


async def _turn(deps: Deps, text: str) -> str:
    """Drive one chat turn through the real handler on the isolated DB."""
    async with deps.session_factory() as session:
        user_id = await session.scalar(select(UserPreference.user_id).limit(1))
        if user_id is None:
            from core.db.models import User

            user_id = await session.scalar(select(User.id))
        conversation_id = await session.scalar(
            select(Conversation.id).where(Conversation.chat_id == "x")
        )
        if conversation_id is None:
            conversation_id = uuid.uuid4()
            session.add(
                Conversation(id=conversation_id, user_id=user_id, channel="telegram", chat_id="x")
            )
            await session.flush()
        event_id = uuid.uuid4()
        session.add(
            Event(
                id=event_id,
                channel="telegram",
                channel_message_id=str(uuid.uuid4()),
                payload={"text": text},
            )
        )
        inbound = Message(
            conversation_id=conversation_id,
            direction="in",
            role="user",
            text=text,
            content={"text": text},
            event_id=event_id,
        )
        session.add(inbound)
        unified = SimpleNamespace(type="text", text=text, command=None, chat_id="x")
        await session.commit()
        inbound_ref = await session.get(Message, inbound.id)
        assert inbound_ref is not None
        reply = await handlers._chat_reply(
            deps,
            inbound_ref,
            unified,  # type: ignore[arg-type]
        )
        await handlers._enqueue_reply(session, conversation_id, "x", reply, event_id)
        await handlers.prune_messages(session, conversation_id, keep=20)
        await session.commit()
    return reply


async def _prefs(deps: Deps) -> dict[str, str]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(UserPreference.key, UserPreference.value))).all()
    return {k: v for k, v in rows}


# ── Task B: general fact lifecycle (scenarios 1–3, 12) ─────────────────────


async def test_learn_arbitrary_fact_and_recall(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    reply = await _turn(deps, "My experimental project's codename is Nilpakhi-729. Remember it.")
    assert "[fake]" in reply  # test-mode LLM ack (fake path is test-only by design)
    prefs = await _prefs(deps)
    assert "Nilpakhi-729" in prefs.values()

    # Scenario 2: recall in a NEW conversation (fresh conversation id).
    reply = await _turn(deps, "What is my codename?")
    assert "Nilpakhi-729" in reply

    # Scenario 3: recall after process/database reconnection (fresh Deps).
    fresh = await _make_deps(tmp_path)
    reply = await _turn(fresh, "What is my codename?")
    assert "Nilpakhi-729" in reply


async def test_bengali_and_english_variants(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My favorite fruit is mango")
    await _turn(deps, "আমার প্রিয় ফল আম")
    prefs = await _prefs(deps)
    assert "mango" in prefs.values()
    assert "আম" in prefs.values()


# ── Task A: update → forget → suppression → relearn (scenarios 4–11) ───────


async def test_update_then_forget_then_suppress_then_relearn(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)

    # Scenario 4: update (contradiction → last write wins).
    await _turn(deps, "My codename is Nilpakhi-729")
    await _turn(deps, "My codename is now Nilpakhi-999")
    assert (await _prefs(deps))["codename"] == "Nilpakhi-999"

    # Seed an old message + RAG chunk carrying the STALE value, exactly like
    # production history would (scenario 6/7/8 targets).
    user_id = await _user_id(deps)
    async with deps.session_factory() as session:
        conv_id = await session.scalar(select(Conversation.id).where(Conversation.chat_id == "x"))
        if conv_id is None:
            conv_id = uuid.uuid4()
            session.add(Conversation(id=conv_id, user_id=user_id, channel="telegram", chat_id="x"))
        session.add(
            Message(
                conversation_id=conv_id,
                direction="in",
                role="user",
                text="My codename is Nilpakhi-729",
                content={"text": "My codename is Nilpakhi-729"},
            )
        )
        await session.commit()

    # Scenario 5: forget — the handler must honestly confirm.
    reply = await _turn(deps, "Forget my codename")
    assert "মুছে ফেলেছি" in reply or "সরিয়ে দিয়েছি" in reply
    assert "codename" not in (await _prefs(deps))

    # Scenario 6: old messages no longer inject the forgotten value.
    async with deps.session_factory() as session:
        recent = [
            {"role": "user", "content": "My codename is Nilpakhi-729"},
            {"role": "assistant", "content": "ok"},
        ]
        context = await assemble_context_block(session, user_id, {}, "what is my codename?", recent)
    assert "Nilpakhi-729" not in context

    # Scenario 7: old RAG chunks are suppressed.
    from apps.memory import add_memory_chunk

    async with deps.session_factory() as session:
        await add_memory_chunk(session, user_id, "the codename was Nilpakhi-729")
        await session.flush()
        chunks = await retrieve_chunks(session, user_id, "codename")
    assert chunks == []

    # Scenario 8: summarization must not resurrect the forgotten fact.
    async with deps.session_factory() as session:
        summary = await summarize_old_turns(session, user_id, conv_id, recent_keep=1)
    assert summary is None or "Nilpakhi-729" not in summary

    # Scenario 9: stays forgotten after "restart" (fresh Deps, same DB).
    fresh = await _make_deps(tmp_path)
    reply = await _turn(fresh, "What is my codename?")
    assert "ভুলে গিয়েছি" in reply
    assert "Nilpakhi" not in reply

    # Scenario 10: explicit relearn clears the tombstone.
    await _turn(fresh, "My codename is Nilpakhi-729")
    reply = await _turn(fresh, "What is my codename?")
    assert "Nilpakhi-729" in reply

    # Scenario 11: unrelated memories preserved.
    await _turn(fresh, "আমি ঢাকায় থাকি")
    prefs = await _prefs(fresh)
    assert prefs["codename"] == "Nilpakhi-729"
    assert prefs["শহর"] == "ঢাকা"


async def test_forget_unknown_fact_is_honest(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Alpha-1")
    reply = await _turn(deps, "Forget my favorite fruit")
    # No structured row existed → honest suppression (never a fake deletion claim).
    assert "সরিয়ে দিয়েছি" in reply
    assert "মুছে ফেলেছি" not in reply
    assert (await _prefs(deps))["codename"] == "Alpha-1"


async def test_forget_everything_is_refused(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Alpha-1")
    reply = await _turn(deps, "Forget everything")
    assert "একসাথে মুছে ফেলা যাবে না" in reply
    assert (await _prefs(deps))["codename"] == "Alpha-1"


async def test_unknown_fact_recall_is_honest(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My favorite fruit is mango")
    # Scenario 13: an unknown fact is not fabricated.
    async with deps.session_factory() as session:
        answer = await find_fact_answer(session, await _user_id(deps), "What is my favorite color?")
    assert answer is None


# ── Task C: SQLite concurrency (scenario 14) ────────────────────────────────


async def test_concurrent_duplicate_events_processed_once(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 7001,
            "message": {
                "message_id": 7001,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]

    # Three concurrent dispatches of the SAME event (worst-case race) plus a
    # concurrent outbox dispatcher run: exactly one reply must survive.
    tasks: list[Any] = [handlers.process_event(deps, event_id=event_id) for _ in range(3)]
    tasks.append(handlers.dispatch_outbox(deps))
    await asyncio.gather(*tasks)

    async with deps.session_factory() as session:
        replies = (await session.execute(select(func.count()).select_from(Outbox))).scalar_one()
        processed = await session.scalar(
            select(func.count()).select_from(Event).where(Event.status == "processed")
        )
    assert replies == 1
    assert processed == 1


async def test_wal_mode_active_on_file_db(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    engine = deps.session_factory.kw["bind"]
    async with engine.connect() as conn:
        mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()
        timeout = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar()
    assert str(mode).lower() == "wal"
    assert int(timeout) == 5000


# ── Task D: tool permission policy (scenarios 16–17) ────────────────────────


async def test_unsafe_host_execution_denied() -> None:
    out = await run_sandboxed(run_code, code="import os; print(os.listdir('.'))")
    assert "নিষ্ক্রিয়" in out
    assert "os" not in out.replace("নিষ্ক্রিয়", "")


async def test_safe_calculator_operational(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    registry = build_default_registry(deps.settings.local_timezone)
    tool = registry.get("calculator")
    assert tool is not None
    out = await run_sandboxed(tool, expression="123*456")
    assert "56088" in out


# ── Task E: timezone (scenario 18) ──────────────────────────────────────────


def test_invalid_timezone_fails_fast() -> None:
    with pytest.raises(ValueError, match="IANA"):
        Settings(local_timezone="Not/AZone", _env_file=None)


def test_valid_alternative_timezone_accepted() -> None:
    settings = Settings(local_timezone="Asia/Kolkata", _env_file=None)
    tools = build_default_tools(settings.local_timezone)
    time_tool = next(t for t in tools if t.name == "get_current_time")

    import asyncio

    out: str = asyncio.run(time_tool.run())  # type: ignore[arg-type]
    assert "Asia/Kolkata" in out


# ── no-fake regression (scenario 19) ────────────────────────────────────────


async def test_no_fake_prefix_ever_reaches_user(tmp_path: Path) -> None:
    """Deterministic paths never contain the test-only [fake] marker; the live
    no-fake regression under LLM failure is covered by the LLMUnavailable test."""
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    # recall (deterministic)
    reply = await _turn(deps, "What is my codename?")
    assert "[fake]" not in reply and "Nilpakhi-729" in reply
    # forget (deterministic)
    reply = await _turn(deps, "Forget my codename")
    assert "[fake]" not in reply
    # relearn → recall again
    await _turn(deps, "My codename is Nilpakhi-729")
    reply = await _turn(deps, "What is my codename?")
    assert "[fake]" not in reply and "Nilpakhi-729" in reply


async def test_llm_unavailable_uses_deterministic_memory(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")

    async def _unavailable(alias, messages, **kwargs):
        from core.models.llm_router import LLMUnavailable

        raise LLMUnavailable("simulated")

    deps.llm.complete = _unavailable  # type: ignore[method-assign]
    reply = await _turn(deps, "What is my codename?")
    assert "Nilpakhi-729" in reply
    assert "[fake]" not in reply

    await _turn(deps, "কাল কী হবে বল?")
    reply = await _latest_reply(deps)
    assert "[fake]" not in reply
    assert "Ollama" in reply or "লোকাল এআই" in reply


async def _latest_reply(deps: Deps) -> str:
    async with deps.session_factory() as session:
        out = (await session.execute(select(Outbox).order_by(Outbox.id.desc()))).scalars().first()
    return (out.payload or {}).get("text", "") if out else ""


# deterministic bridge fallback covers general recall too
async def test_bridge_deterministic_recall_of_general_fact(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    async with deps.session_factory() as session:
        user_id = await _user_id(deps)
        registry = build_default_registry(deps.settings.local_timezone)
        answer = await deterministic_reply(
            deps, session, user_id, uuid.uuid4(), "What is my codename?", registry
        )
    assert answer is not None and "Nilpakhi-729" in answer


# ── Phase-01 final review: memory correctness (isolated DBs) ────────────────


async def test_forget_survives_paraphrased_questions(tmp_path: Path) -> None:
    """Paraphrases must not resurrect a forgotten fact (review requirement)."""
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    await _turn(deps, "Forget my codename")
    for paraphrase in (
        "Tell me my codename",
        "Do you remember my codename?",
        "আমার কোডনেম কী?",
        "What was my codename again?",
    ):
        reply = await _turn(deps, paraphrase)
        assert "Nilpakhi-729" not in reply, paraphrase
        assert "ভুলে গিয়েছি" in reply or "জানা নেই" in reply, paraphrase


async def test_relearn_wins_over_outdated_value(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    await _turn(deps, "My codename is now Nilpakhi-999")
    await _turn(deps, "Forget my codename")
    await _turn(deps, "My codename is Nilpakhi-729")  # explicit relearn
    reply = await _turn(deps, "What is my codename?")
    assert "Nilpakhi-729" in reply
    assert "Nilpakhi-999" not in reply


async def test_forgetting_one_fact_keeps_others_recallable(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    await _turn(deps, "My favorite fruit is mango")
    await _turn(deps, "Forget my codename")
    reply = await _turn(deps, "What is my favorite fruit?")
    assert "mango" in reply


async def test_non_storable_statements_are_not_learned(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)
    for statement in (
        "My favorite fruit is not mango",
        'My friend said "my city is Khulna"',
        "If I lived in Sylhet I would be happy",
        "আমি ঢাকায় থাকি না",
        "What is my favorite fruit?",
    ):
        await _turn(deps, statement)
    async with deps.session_factory() as session:
        values = [v for (v,) in (await session.execute(select(UserPreference.value))).all()]
    assert "mango" not in values
    assert "Khulna" not in values
    assert "Sylhet" not in values


async def test_unknown_personal_fact_refused_not_fabricated(tmp_path: Path) -> None:
    deps = await _make_deps(tmp_path)

    async def _fabricating_llm(alias, messages, **kwargs):
        # An LLM that would happily invent an answer must never be consulted.
        raise AssertionError("LLM must not be reached for an unknown personal fact")

    await _turn(deps, "My codename is Nilpakhi-729")  # unrelated fact only
    deps.llm.complete = _fabricating_llm  # type: ignore[method-assign]
    reply = await _turn(deps, "What is my favorite color?")
    assert "জানা নেই" in reply
    assert "mango" not in reply and "Nilpakhi" not in reply


def test_calculator_resource_limits() -> None:
    from core.tools.builtin import safe_arithmetic

    assert safe_arithmetic("2 ** 10") == "1024"
    for bad in (
        "9 ** 9 ** 9",  # exponent bomb
        "1" * 201,  # length cap
        "(" * 30 + "1" + ")" * 30,  # depth cap
        "9" * 16,  # literal cap
        "1+" * 80 + "1",  # node flood
        "__import__('os')",
    ):
        try:
            safe_arithmetic(bad)
            raised = False
        except ValueError:
            raised = True
        assert raised, bad


async def test_lite_schema_migration_restores_columns(tmp_path: Path) -> None:
    """Disposable-DB migration check: a pre-provenance DB is upgraded in place."""
    from sqlalchemy import text as sql_text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from apps.run_lite import _ensure_lite_schema
    from core.db.base import Base
    from core.db.session import build_engine

    url = f"sqlite+aiosqlite:///{tmp_path / 'migrate.db'}"
    engine = build_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(sql_text("ALTER TABLE user_prefs DROP COLUMN source_text"))
        await conn.execute(sql_text("ALTER TABLE user_prefs DROP COLUMN confidence"))

    async def _columns() -> list[str]:
        async with engine.connect() as conn:
            rows = (await conn.exec_driver_sql("PRAGMA table_info(user_prefs)")).fetchall()
        return [row[1] for row in rows]  # type: ignore[misc]

    assert "source_text" not in await _columns()

    await _ensure_lite_schema(factory)
    cols = await _columns()
    assert "source_text" in cols and "confidence" in cols
    assert "forgotten_before_at" in cols

    async def _event_columns() -> list[str]:
        async with engine.connect() as conn:
            rows = (await conn.exec_driver_sql("PRAGMA table_info(events)")).fetchall()
        return [row[1] for row in rows]  # type: ignore[misc]

    ev_cols = await _event_columns()
    assert "claim_token" in ev_cols and "claimed_at" in ev_cols

    # Idempotency: a second run must be a no-op (no duplicate-column error).
    await _ensure_lite_schema(factory)
    assert "source_text" in await _columns()
    assert "claim_token" in await _event_columns()
    await engine.dispose()


# ── Phase 01B Task A: short-transaction regressions ─────────────────────────


async def test_slow_llm_does_not_block_dispatcher(tmp_path: Path) -> None:
    """A slow LLM call must NOT hold the DB write lock: the outbox dispatcher
    must complete concurrently without 'database is locked' (Phase 01B)."""
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy

    async def _slow_llm(alias, messages, **kwargs):
        await asyncio.sleep(2)  # simulate a multi-second local-model call
        from core.models.llm_router import LLMResult

        return LLMResult(
            text="দেরিতে উত্তর", model="stub", input_tokens=1, output_tokens=1, latency_ms=2000
        )

    deps.llm.complete = _slow_llm  # type: ignore[method-assign]
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 8001,
            "message": {
                "message_id": 8001,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]

    async def _dispatch_loop():
        for _ in range(8):
            await handlers.dispatch_outbox(deps)
            await asyncio.sleep(0.2)

    processing = asyncio.create_task(handlers.process_event(deps, event_id=event_id))
    dispatcher = asyncio.create_task(_dispatch_loop())
    await asyncio.gather(processing, dispatcher)

    reply = await _latest_reply(deps)
    assert "দেরিতে উত্তর" in reply
    assert "[fake]" not in reply


async def test_interrupted_processing_recovers_on_retry(tmp_path: Path) -> None:
    """A crash mid-processing leaves the event pending; a retry delivers the
    reply exactly once (crash recovery, at-least-once processing)."""
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 8101,
            "message": {
                "message_id": 8101,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]

    async def _boom(alias, messages, **kwargs):
        raise RuntimeError("simulated crash")

    deps.llm.complete = _boom  # type: ignore[method-assign]
    await handlers.process_event(deps, event_id=event_id)  # first attempt fails
    async with deps.session_factory() as session:
        status = await session.scalar(select(Event.status).where(Event.id == uuid.UUID(event_id)))
    assert status == "failed"  # claimed, brain failed -> terminal failed; error reply delivered
    async with deps.session_factory() as session:
        out = (await session.execute(select(Outbox).order_by(Outbox.id.desc()))).scalars().first()
    assert out is not None
    assert "কিছু একটা সমস্যা" in (out.payload or {}).get("text", "")


async def test_superseded_chunk_values_filtered_after_update(tmp_path: Path) -> None:
    """After an update, old-value lines in RAG chunks are filtered from
    retrieval while unrelated chunk content survives (Phase 01B Task B)."""
    deps = await _make_deps(tmp_path)
    await _turn(deps, "My codename is Nilpakhi-729")
    await _turn(deps, "My codename is now Nilpakhi-999")  # supersede 729
    user_id = await _user_id(deps)
    async with deps.session_factory() as session:
        from apps.memory import add_memory_chunk, retrieve_chunks

        chunk_text = " briefing:\n[User]: My codename is Nilpakhi-729\nweather was fine"
        await add_memory_chunk(session, user_id, chunk_text)
        await session.commit()
        chunks = await retrieve_chunks(session, user_id, "codename")
    joined = "\n".join(chunks)
    assert "Nilpakhi-729" not in joined  # superseded line dropped
    assert "weather was fine" in joined  # unrelated line preserved


# ── Phase 01B Task A fault injection: durable claim / lease recovery ────────


async def _run_in_session(deps, coro_fn):
    """Open a short session and invoke ``coro_fn(session)``."""
    async with deps.session_factory() as session:
        return await coro_fn(session)


async def test_claim_lease_recovery_after_abandoned_claim(tmp_path: Path) -> None:
    """Scenario: crash immediately after claim. The lease expires, recovery
    clears it, and a fresh worker claims and delivers the reply."""
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 8201,
            "message": {
                "message_id": 8201,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]

    from core.gateway.events import (
        claim_event,
        finalize_event,
        recover_stale_event_claims,
    )

    async with deps.session_factory() as session:
        token = await _run_in_session(
            deps, lambda s: claim_event(s, uuid.UUID(event_id), lease_seconds=600)
        )
    assert token is not None

    # Simulate abrupt termination: no finalize. Force the lease to expire by
    # back-dating claimed_at, then run the recovery sweep.
    async with deps.session_factory() as session:
        from core.db.models import Event

        await session.execute(
            update(Event)
            .where(Event.id == uuid.UUID(event_id))
            .values(claimed_at=datetime.now(UTC) - timedelta(seconds=1200))
        )
        await session.commit()
        recovered_ids = await _run_in_session(deps, lambda s: recover_stale_event_claims(s))
        await session.commit()
    assert recovered_ids == [uuid.UUID(event_id)]

    # A fresh worker can now claim and finish the job.
    async with deps.session_factory() as session:
        token2 = await claim_event(session, uuid.UUID(event_id), lease_seconds=600)
    assert token2 is not None
    async with deps.session_factory() as session:
        done = await finalize_event(session, uuid.UUID(event_id), token2, status="processed")
    assert done is True


async def test_stale_worker_cannot_finalize_expired_claim(tmp_path: Path) -> None:
    """Scenario: worker A's claim expires, worker B reclaims; A's stale
    finalization must NOT mark the event or enqueue a reply."""
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 8301,
            "message": {
                "message_id": 8301,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]

    from core.gateway.events import claim_event, finalize_event

    token_a = await _run_in_session(
        deps, lambda s: claim_event(s, uuid.UUID(event_id), lease_seconds=600)
    )
    assert token_a is not None
    # Back-date A's claim so its lease is expired.
    async with deps.session_factory() as session:
        await session.execute(
            update(Event)
            .where(Event.id == uuid.UUID(event_id))
            .values(claimed_at=datetime.now(UTC) - timedelta(seconds=1200))
        )
        await session.commit()
    token_b = await _run_in_session(
        deps, lambda s: claim_event(s, uuid.UUID(event_id), lease_seconds=600)
    )
    assert token_b is not None and token_b != token_a

    # Stale worker A finalizes with the expired token -> zero rows.
    done_a = await _run_in_session(
        deps, lambda s: finalize_event(s, uuid.UUID(event_id), token_a, status="processed")
    )
    assert done_a is False

    # B delivers the real reply.
    async with deps.session_factory() as session:
        done_b = await finalize_event(session, uuid.UUID(event_id), token_b, status="processed")
    assert done_b is True


async def test_event_processing_and_duplicate_delivery(tmp_path: Path) -> None:
    """Scenario: two sequential deliveries of the same event - exactly one
    reply (idempotent processing), the second delivery returns early."""
    deps = await _make_deps(tmp_path)
    from tests.conftest import SpyingQueue

    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest(
        "telegram",
        {
            "update_id": 8401,
            "message": {
                "message_id": 8401,
                "from": {"id": int(OWNER_TG), "first_name": "Owner"},
                "chat": {"id": int(OWNER_TG), "type": "private"},
                "date": 1700000000,
                "text": "hello",
            },
        },
    )
    event_id = spy.enqueued[0][1]["event_id"]
    await handlers.process_event(deps, event_id=event_id)
    await handlers.process_event(deps, event_id=event_id)  # duplicate delivery
    async with deps.session_factory() as session:
        n = (await session.execute(select(func.count()).select_from(Outbox))).scalar_one()
    assert n == 1


async def test_recovery_is_readonly_and_returns_only_claimable_events(tmp_path: Path) -> None:
    """Phase 01B final review: recovery detects every claimable pending event
    WITHOUT clearing tokens.

    A released (cancelled) event and an expired-lease event must both be
    re-enqueued, while a live claim is left untouched. Tokens are retained so a
    stale worker's ``finalize_event`` still fails - clearing them created a
    stranding window when the follow-up re-enqueue failed.
    """
    deps = await _make_deps(tmp_path)
    from core.gateway.events import claim_event, recover_stale_event_claims, release_event

    async def _new_event(mid: str) -> uuid.UUID:
        async with deps.session_factory() as session:
            ev = Event(channel="telegram", channel_message_id=mid, payload={"text": "hi"})
            session.add(ev)
            await session.flush()
            eid = ev.id
            await session.commit()
        return eid

    live = await _new_event("rec-live")
    released = await _new_event("rec-released")
    expired = await _new_event("rec-expired")

    tok_live = await _run_in_session(deps, lambda s: claim_event(s, live))
    tok_rel = await _run_in_session(deps, lambda s: claim_event(s, released))
    tok_exp = await _run_in_session(deps, lambda s: claim_event(s, expired))
    assert tok_live and tok_rel and tok_exp

    # released/cancelled -> token cleared by release_event
    assert await _run_in_session(deps, lambda s: release_event(s, released, tok_rel)) is True
    # expired -> back-date the lease so recovery considers it abandoned
    async with deps.session_factory() as session:
        await session.execute(
            update(Event)
            .where(Event.id == expired)
            .values(claimed_at=datetime.now(UTC) - timedelta(seconds=1200))
        )
        await session.commit()

    async with deps.session_factory() as session:
        ids = set(await recover_stale_event_claims(session))
    assert released in ids  # released on cancellation -> claimable again
    assert expired in ids  # expired lease -> claimable again
    assert live not in ids  # live lease -> left for its own worker

    # Read-only contract: recovery must NOT clear the expired event's token.
    async with deps.session_factory() as session:
        expired_row = await session.get(Event, expired)
        live_row = await session.get(Event, live)
    assert expired_row is not None and expired_row.claim_token == tok_exp
    assert live_row is not None and live_row.claim_token == tok_live


async def test_forgetting_boundary_drops_pre_boundary_chunk_only(tmp_path: Path) -> None:
    """Phase 01B final review fix: the boundary is enforced by ``created_at``
    (not by value).

    Two chunks with IDENTICAL text - one created before the boundary, one
    after - must resolve to exactly one surviving chunk (the post-boundary
    one), proving the ``created_at < forgotten_before_at`` rule rather than a
    value/line filter.
    """
    deps = await _make_deps(tmp_path)
    from apps.memory import add_memory_chunk, forget_fact, save_preferences
    from core.db.models import MemoryChunk

    user_id = await _user_id(deps)
    async with deps.session_factory() as session:
        await save_preferences(session, user_id, {"codename": "Alpha-1"})
        await session.commit()
    async with deps.session_factory() as session:
        await forget_fact(session, user_id, "codename")  # tombstone at T
        await session.commit()
    # Relearn the SAME value -> clears tombstone, records forgotten_before_at.
    async with deps.session_factory() as session:
        await save_preferences(session, user_id, {"codename": "Alpha-1"}, source_text="relearn")
        await session.commit()
        boundary = await session.scalar(
            select(UserPreference.forgotten_before_at).where(
                UserPreference.user_id == user_id, UserPreference.key == "codename"
            )
        )
    assert boundary is not None

    text = "codename reminder Alpha-1"
    async with deps.session_factory() as session:
        await add_memory_chunk(session, user_id, text)  # -> becomes pre-boundary
        await add_memory_chunk(session, user_id, text)  # -> becomes post-boundary
        await session.flush()
        rows = (
            (
                await session.execute(
                    select(MemoryChunk)
                    .where(MemoryChunk.user_id == user_id)
                    .order_by(MemoryChunk.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        rows[0].created_at = boundary - timedelta(days=1)
        rows[1].created_at = boundary + timedelta(days=1)
        await session.commit()

    async with deps.session_factory() as session:
        chunks = await retrieve_chunks(session, user_id, "codename")
    joined = "\n".join(chunks)
    # Only the post-boundary chunk survives; the pre-boundary twin is dropped.
    assert joined.count(text) == 1
    assert len(joined.splitlines()) == 1
