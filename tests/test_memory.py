"""Step 4 memory: preference learning/recall, history pruning, prompt injection."""

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import func, select

from apps.memory import (
    extract_preferences,
    format_preferences,
    load_preferences,
    prune_messages,
    save_preferences,
)
from apps.worker import handlers
from core.db.models import Conversation, Message, Outbox
from tests.conftest import SpyingQueue, bootstrap_owner

# ── preference extraction ───────────────────────────────────────────────────


def test_extract_name() -> None:
    assert extract_preferences("আমার নাম রহিম") == {"নাম": "রহিম"}
    assert extract_preferences("আমার নাম হলো রহিম") == {"নাম": "রহিম"}


def test_extract_city() -> None:
    assert extract_preferences("আমি ঢাকায় থাকি") == {"শহর": "ঢাকা"}
    assert extract_preferences("আমার শহর ঢাকা") == {"শহর": "ঢাকা"}


def test_extract_both_name_and_city() -> None:
    assert extract_preferences("আমার নাম রহিম, আমি ঢাকায় থাকি") == {"নাম": "রহিম", "শহর": "ঢাকা"}


def test_extract_questions_are_not_saves() -> None:
    assert extract_preferences("আমার নাম কী?") == {}
    assert extract_preferences("আমি কোথায় থাকি?") == {}
    assert extract_preferences("তুমি কে?") == {}


def test_extract_forget_requests_are_not_learned() -> None:
    assert extract_preferences("আমার নাম ভুলে যাও") == {}
    assert extract_preferences("ভুলে যাও আমার নাম") == {}


def test_bengali_name_key_matches_forget_target() -> None:
    from apps.memory import _match_pref_key

    assert _match_pref_key("আমার নাম", ["নাম"]) == "নাম"
    assert _match_pref_key("ভুলে যাও আমার নাম", ["নাম"]) == "নাম"


# ── persistence ─────────────────────────────────────────────────────────────


async def test_save_and_load_preferences_upsert(fake_deps) -> None:
    await bootstrap_owner(fake_deps)
    owner_id = await _owner_id(fake_deps)

    async with fake_deps.session_factory() as session:
        await save_preferences(session, owner_id, {"নাম": "রহিম", "শহর": "ঢাকা"})
        await session.commit()
    async with fake_deps.session_factory() as session:
        assert await load_preferences(session, owner_id) == {"নাম": "রহিম", "শহর": "ঢাকা"}
        # upsert overwrite keeps the other key intact
        await save_preferences(session, owner_id, {"নাম": "করিম"})
        await session.commit()
    async with fake_deps.session_factory() as session:
        prefs = await load_preferences(session, owner_id)
        assert prefs["নাম"] == "করিম"
        assert prefs["শহর"] == "ঢাকা"


async def _owner_id(deps) -> uuid.UUID:
    from core.db.models import User

    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
    if not isinstance(uid, uuid.UUID):
        raise AssertionError("owner user not found")
    return uid


def test_format_preferences() -> None:
    assert format_preferences({"নাম": "রহিম", "শহর": "ঢাকা"}) == "User info: নাম=রহিম, শহর=ঢাকা"


# ── pruning ─────────────────────────────────────────────────────────────────


async def test_prune_keeps_last_20(fake_deps) -> None:
    await bootstrap_owner(fake_deps)
    async with fake_deps.session_factory() as session:
        conv_id = uuid.uuid4()
        session.add(Conversation(id=conv_id, channel="telegram", chat_id="12345"))
        await session.flush()
        for i in range(25):
            session.add(
                Message(
                    conversation_id=conv_id,
                    direction="in" if i % 2 == 0 else "out",
                    role="user" if i % 2 == 0 else "assistant",
                    text=f"msg-{i}",
                    content={"text": f"msg-{i}"},
                )
            )
        await session.commit()

        removed = await prune_messages(session, conv_id, keep=20)
        await session.commit()

    assert removed == 5
    async with fake_deps.session_factory() as session:
        count = (
            await session.execute(
                select(func.count()).select_from(Message).where(Message.conversation_id == conv_id)
            )
        ).scalar_one()
        first = await session.scalar(
            select(Message.text).where(Message.conversation_id == conv_id).order_by(Message.id)
        )
    assert count == 20
    assert first == "msg-5"  # oldest five (msg-0..4) pruned


# ── prompt injection through the handler ────────────────────────────────────


async def test_chat_reply_injects_preferences_and_recalls_deterministically(
    fake_deps, monkeypatch
) -> None:
    """Profile lands in the context block, and recall is answered directly from
    SQLite (no second LLM round-trip, so it's hallucination-proof)."""
    await bootstrap_owner(fake_deps)
    captured: list[list[dict]] = []

    async def _fake_complete(alias, messages, **kwargs):
        captured.append([dict(m) for m in messages])
        return SimpleNamespace(
            text="আপনার নাম রহিম।", model="stub", input_tokens=1, output_tokens=1, latency_ms=1
        )

    monkeypatch.setattr(fake_deps.llm, "complete", _fake_complete)

    # First turn: learn the name (goes through the LLM, ctx includes profile).
    await _ingest_and_process(fake_deps, "আমার নাম রহিম")
    assert captured and "নাম=রহিম" in captured[0][0]["content"]

    # Second turn: recall must NOT call the LLM — deterministic ground truth.
    calls_before = len(captured)
    await _ingest_and_process(fake_deps, "আমার নাম কী?")
    assert len(captured) == calls_before

    async with fake_deps.session_factory() as session:
        out = (await session.execute(select(Outbox).order_by(Outbox.id.desc()))).scalars().first()
    assert out is not None and "রহিম" in (out.payload or {}).get("text", "")


async def _ingest_and_process(deps, text: str) -> None:
    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest("telegram", _owner_message(text))
    event_id = spy.enqueued[0][1]["event_id"]
    await handlers.process_event(deps, event_id=event_id)


def _owner_message(text: str) -> dict:
    return {
        "update_id": int(uuid.uuid4().int % 2_000_000_000),
        "message": {
            "message_id": int(uuid.uuid4().int % 2_000_000_000),
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": int(datetime.now().timestamp()),
            "text": text,
        },
    }
