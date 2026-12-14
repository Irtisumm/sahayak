"""Phase 02 live-acceptance hotfix regressions (full-pipeline).

Reproduces the owner's exact Telegram failures through handlers._chat_reply, and
covers entity-aware routing, Banglish learning, unrelated-fact rejection, and
negative/hypothetical safety. Embeddings stay disabled.

Values here are SYNTHETIC (Orion-*, Nova-*) - never real personal data.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import func, select

from core.config import Settings
from core.db.models import Conversation, Event, MemoryEpisode, MemoryFact, Message, User
from core.db.session import create_all
from core.deps import Deps
from core.security.auth import AuthService


def _settings(db: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{db}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token="t",
        telegram_api_base="https://api.telegram.org",
        telegram_webhook_secret="s",
        owner_telegram_id="555001",
        owner_name="Jahid",
        _env_file=None,
    )


async def _deps(tmp_path: Path) -> Deps:
    deps = Deps(_settings(tmp_path / "hotfix.db"))
    await create_all(deps.session_factory)
    async with deps.session_factory() as session:
        await AuthService().ensure_owner(session, telegram_id="555001")
        await session.commit()
    return deps


async def _uid(deps: Deps) -> uuid.UUID:
    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
    assert uid is not None
    return cast("uuid.UUID", uid)


async def _turn(deps: Deps, text: str) -> str:
    """Drive one turn through the REAL handler pipeline."""
    from apps.worker import handlers

    async with deps.session_factory() as session:
        uid = await session.scalar(select(User.id))
        cid = await session.scalar(select(Conversation.id).where(Conversation.chat_id == "x"))
        if cid is None:
            cid = uuid.uuid4()
            session.add(Conversation(id=cid, user_id=uid, channel="telegram", chat_id="x"))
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
    unified = type("U", (), {"type": "text", "text": text, "command": None, "chat_id": "x"})()
    return await handlers._chat_reply(deps, ref, unified)


# ── The exact observed Telegram failures ───────────────────────────────────


async def test_failure_1_bengali_project_name_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-729")
    reply = await _turn(deps, "আমার টেস্ট প্রজেক্টের নাম কী?")
    assert "Orion-729" in reply
    assert "Jahid" not in reply


async def test_failure_2_banglish_robot_learning_and_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-888")
    await _turn(deps, "amar test robot er nam Nova-729")
    reply = await _turn(deps, "What is my test robot's name?")
    assert "Nova-729" in reply
    assert "Orion-888" not in reply


async def test_failure_3_bengali_robot_not_owner_name(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "amar test robot er nam Nova-729")
    reply = await _turn(deps, "আমার টেস্ট রোবটের নাম কী?")
    assert "Nova-729" in reply
    assert "Jahid" not in reply


@pytest.mark.parametrize("query", ["What is my test animal?", "What is my test vehicle?"])
async def test_failure_4_5_unknown_entity_is_honest(tmp_path: Path, query: str) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-888")
    reply = await _turn(deps, query)
    assert "Orion-888" not in reply
    assert "জানা নেই" in reply or "মনে রাখিনি" in reply


async def test_failure_6_forget_hides_entity_and_owner_name(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-729")
    await _turn(deps, "Forget my test project")
    reply = await _turn(deps, "আমার টেস্ট প্রজেক্টের নাম কী?")
    assert "Orion-729" not in reply
    assert "Jahid" not in reply


# ── Entity-aware routing: owner name still works ───────────────────────────


async def test_owner_name_still_recalls_directly(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    from apps.memory import save_preferences

    async with deps.session_factory() as session:
        uid = await _uid(deps)
        await save_preferences(session, uid, {"নাম": "Jahid"}, source_text="আমার নাম জাহিদ")
        await session.commit()
    assert "Jahid" in await _turn(deps, "আমার নাম কী?")
    assert "Jahid" in await _turn(deps, "what is my name?")


async def test_owner_name_does_not_answer_entity_question(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    from apps.memory import save_preferences

    async with deps.session_factory() as session:
        uid = await _uid(deps)
        await save_preferences(session, uid, {"নাম": "Jahid"}, source_text="আমার নাম জাহিদ")
        await session.commit()
    reply = await _turn(deps, "আমার টেস্ট রোবটের নাম কী?")
    assert "Jahid" not in reply


# ── Unseen entity types / arbitrary keys ───────────────────────────────────


@pytest.mark.parametrize(
    ("learn", "query", "expected"),
    [
        ("My test telescope is Vega-11", "What is my test telescope?", "Vega-11"),
        ("My test garden is Rosarium-4", "What is my test garden?", "Rosarium-4"),
        ("amar test drone er nam Falcon-9", "What is my test drone's name?", "Falcon-9"),
    ],
)
async def test_unseen_entity_types_work(
    tmp_path: Path, learn: str, query: str, expected: str
) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, learn)
    assert expected in await _turn(deps, query)


async def test_multiple_unrelated_facts_coexist(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-111")
    await _turn(deps, "My test robot is Nova-222")
    await _turn(deps, "My test vehicle is Bolt-333")
    assert "Orion-111" in await _turn(deps, "What is my test project?")
    assert "Nova-222" in await _turn(deps, "What is my test robot?")
    assert "Bolt-333" in await _turn(deps, "What is my test vehicle?")


# ── Cross-language recall of learned facts ─────────────────────────────────


async def test_english_learning_bengali_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-501")
    assert "Orion-501" in await _turn(deps, "আমার টেস্ট প্রজেক্টের নাম কী?")


async def test_bengali_learning_english_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "আমার টেস্ট প্রজেক্ট Orion-502")
    assert "Orion-502" in await _turn(deps, "What is my test project?")


async def test_banglish_learning_english_and_bengali_recall(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "amar test robot er nam Nova-503")
    assert "Nova-503" in await _turn(deps, "What is my test robot's name?")
    assert "Nova-503" in await _turn(deps, "আমার টেস্ট রোবটের নাম কী?")


# ── Correction / relearning ────────────────────────────────────────────────


async def test_entity_correction_supersedes(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-A")
    await _turn(deps, "My test project is Orion-B")
    reply = await _turn(deps, "What is my test project?")
    assert "Orion-B" in reply
    assert "Orion-A" not in reply


# ── Negative / hypothetical safety across representations ──────────────────


@pytest.mark.parametrize(
    "statement",
    [
        "If my test animal were a tiger, that would be interesting.",
        "My test vehicle is not a Ferrari.",
    ],
)
async def test_hypothetical_and_negation_create_no_memory(tmp_path: Path, statement: str) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, statement)
    async with deps.session_factory() as session:
        facts = await session.scalar(select(func.count()).select_from(MemoryFact))
        episodes = await session.scalar(select(func.count()).select_from(MemoryEpisode))
    assert facts == 0
    assert episodes == 0  # not even retained as an episode
    reply = await _turn(deps, "What is my test animal?")
    assert "tiger" not in reply.lower()


# ── Deterministic tools + durable pipeline unchanged ───────────────────────


async def test_clock_and_calculator_still_deterministic(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    assert "সময়:" in await _turn(deps, "এখন কয়টা বাজে?")
    assert await _turn(deps, "123 * 456 কত?") == "[calculator] ফলাফল: 56088"


async def test_legacy_authoritative_value_still_wins(tmp_path: Path) -> None:
    """Rollback-authoritative rule must survive the routing changes."""
    from apps.memory_v2 import recall as vm2_recall
    from core.db.models import UserPreference
    from core.memory.facts import Fact
    from core.memory.store import build_default_store

    deps = await _deps(tmp_path)
    uid = await _uid(deps)
    store = build_default_store()
    async with deps.session_factory() as session:
        await store.upsert_fact(session, uid, Fact(key="codename", value="STALE-HOTFIX"))
        await session.commit()
    async with deps.session_factory() as session:
        session.add(UserPreference(user_id=uid, key="codename", value="LEGACY-WINS"))
        await session.commit()
    async with deps.session_factory() as session:
        result = await vm2_recall(session, uid, "what is my codename?")
    assert "STALE-HOTFIX" not in [i.value for i in result.items]


# ── Task B: similar-entity disambiguation ──────────────────────────────────


async def test_two_named_projects_do_not_cross(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-A")
    await _turn(deps, "My other project is Orion-B")
    assert "Orion-A" in await _turn(deps, "What is my test project?")
    assert "Orion-B" in await _turn(deps, "What is my other project?")


async def test_two_named_robots_do_not_cross(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test robot is Nova-A")
    await _turn(deps, "My other robot is Nova-B")
    assert "Nova-A" in await _turn(deps, "What is my test robot?")
    assert "Nova-B" in await _turn(deps, "What is my other robot?")


async def test_similar_attribute_on_different_entities(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-C")
    await _turn(deps, "My test project lead is Karim-C")
    project = await _turn(deps, "What is my test project?")
    assert "Orion-C" in project
    assert "Karim-C" not in project


async def test_ambiguous_bare_entity_name_is_not_guessed(tmp_path: Path) -> None:
    """Two robots and a query that does not distinguish them -> honest unknown."""
    deps = await _deps(tmp_path)
    await _turn(deps, "My test robot is Nova-X")
    await _turn(deps, "My other robot is Nova-Y")
    reply = await _turn(deps, "What is my robot's name?")
    assert "Nova-X" not in reply
    assert "Nova-Y" not in reply


async def test_unknown_entity_with_conflicting_descriptor_is_unknown(tmp_path: Path) -> None:
    """ "other project" when only ``test_project`` exists must not resolve."""
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-D")
    reply = await _turn(deps, "What is my other project?")
    assert "Orion-D" not in reply


async def test_bare_name_question_without_possessive_is_unknown(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    from apps.memory import save_preferences

    async with deps.session_factory() as session:
        uid = await _uid(deps)
        await save_preferences(session, uid, {"নাম": "Jahid"}, source_text="আমার নাম জাহিদ")
        await session.commit()
    reply = await _turn(deps, "What is the name?")
    assert "Jahid" not in reply


# ── Task B: cross-language correction and forgetting ──────────────────────


async def test_cross_language_correction(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "amar test robot er nam Nova-OLD")  # Banglish learn
    await _turn(deps, "My test robot is Nova-NEW")  # English correction
    assert "Nova-NEW" in await _turn(deps, "আমার টেস্ট রোবটের নাম কী?")
    assert "Nova-OLD" not in await _turn(deps, "What is my test robot?")


async def test_cross_language_forgetting(tmp_path: Path) -> None:
    deps = await _deps(tmp_path)
    await _turn(deps, "My test project is Orion-F")
    await _turn(deps, "Forget my test project")
    for query in ("What is my test project?", "আমার টেস্ট প্রজেক্টের নাম কী?"):
        reply = await _turn(deps, query)
        assert "Orion-F" not in reply


# ── Task B: F1 with the owner name present (live vs reproduced discrepancy) ──


async def test_f1_entity_wins_even_when_owner_name_exists(tmp_path: Path) -> None:
    """The reproduced F1 had no owner-name pref; the live one did.

    With the profile populated, the entity question must still return the project
    value - never the owner's name.
    """
    deps = await _deps(tmp_path)
    from apps.memory import save_preferences

    async with deps.session_factory() as session:
        uid = await _uid(deps)
        await save_preferences(session, uid, {"নাম": "Jahid"}, source_text="আমার নাম জাহিদ")
        await session.commit()
    await _turn(deps, "My test project is Orion-729")
    reply = await _turn(deps, "আমার টেস্ট প্রজেক্টের নাম কী?")
    assert "Orion-729" in reply
    assert "Jahid" not in reply
