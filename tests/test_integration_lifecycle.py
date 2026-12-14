"""Regression gates for the full incoming-message -> response lifecycle.

Every test drives SIMULATED Telegram updates through the REAL pipeline
(``gateway.ingest`` -> inline ``process_event`` -> ``handlers._chat_reply`` ->
outbox -> captured ``sendMessage``) on a disposable SQLite file with
``llm_mode="fake"``: fully deterministic, no bot, no network, no production DB.

Covered (matches the lifecycle demo in ``apps/integration_demo.py``):

1. deterministic calculator tool (42) with no inference;
2. a taught fact is durably committed to BOTH memory layers;
3. the D3 ack gate accepts a storage acknowledgement only when the fact for
   this turn is verifiably present (read back from the stores);
4. the same gate replaces an unbacked acknowledgement with the honest notice;
5. the learned value survives a simulated restart (new Deps, same sqlite file);
6. an unknown Telegram sender is refused with no side effects beyond the audit;
7. a duplicate update (same Telegram message id) is processed exactly once;
8. replaying an already-processed event id produces no second reply.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from apps.integration_demo import (
    OBSERVATORY_VALUE,
    STORAGE_ACK,
    STRANGER_TELEGRAM_ID,
    LifecycleHarness,
    ScriptedLLM,
)
from apps.worker import handlers
from core.db.models import AuditLog, Event, Message


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> AsyncIterator[LifecycleHarness]:
    """A disposable DB plus the real pipeline, torn down after each test."""
    instance = LifecycleHarness(tmp_path / "lifecycle.db")
    await instance.start()
    try:
        yield instance
    finally:
        await instance.close()


async def test_calculator_turn_returns_deterministic_answer(harness: LifecycleHarness) -> None:
    """(1) "What is 6*7?" is answered by the bounded calculator tool, not a model."""
    turn = await harness.send("What is 6*7?")

    assert len(turn.replies) == 1
    assert "42" in turn.replies[0]
    # No inference happened, and the deterministic answer still went through the
    # durable outbox.
    counts = await harness.counts()
    assert counts["outbox_sent"] == 1
    assert counts["messages_out"] == 1


async def test_teach_turn_is_stored_in_both_memory_layers(harness: LifecycleHarness) -> None:
    """(2) The statement is durably stored; the reply makes no unbacked claim."""
    turn = await harness.send(f"My observatory is {OBSERVATORY_VALUE}")

    assert len(turn.replies) == 1
    # The stock FakeLLM only echoes, so it emits no storage acknowledgement —
    # honest behaviour: nothing is claimed that the gate would have to reject.
    assert not handlers._STORAGE_ACK_RE.search(turn.replies[0])

    values = await harness.stored_values()
    assert OBSERVATORY_VALUE in values["memory_facts"], await harness.active_facts()
    assert OBSERVATORY_VALUE in values["user_prefs"], await harness.preferences()


async def test_storage_ack_gate_accepts_durably_backed_ack(
    harness: LifecycleHarness,
) -> None:
    """(3) A model ack is passed through once read-back verifies the commit."""
    original = harness.deps.llm
    harness.deps.llm = ScriptedLLM(harness.deps.settings, STORAGE_ACK)
    try:
        turn = await harness.send("My telescope is Anvil-77")
    finally:
        harness.deps.llm = original

    assert turn.replies == [STORAGE_ACK]
    facts = await harness.active_facts()
    assert facts.get("telescope") == "Anvil-77", facts


async def test_storage_ack_gate_replaces_unbacked_ack(harness: LifecycleHarness) -> None:
    """(4) A negated statement commits nothing, so the ack is not sent."""
    original = harness.deps.llm
    harness.deps.llm = ScriptedLLM(harness.deps.settings, STORAGE_ACK)
    try:
        turn = await harness.send(f"My observatory is not {OBSERVATORY_VALUE}")
    finally:
        harness.deps.llm = original

    assert turn.replies == [handlers._MEMORY_NOT_STORED_NOTICE]
    assert STORAGE_ACK not in turn.replies
    assert OBSERVATORY_VALUE not in (await harness.active_facts()).values()


async def test_learned_value_survives_a_restart(harness: LifecycleHarness) -> None:
    """(5) Durability: a NEW Deps on the SAME sqlite file still recalls the fact."""
    await harness.send(f"My observatory is {OBSERVATORY_VALUE}")
    db_path = harness.db_path
    await harness.close()

    restarted = LifecycleHarness(db_path)
    await restarted.start(reset_schema=False)
    try:
        turn = await restarted.send("What is my observatory?")
    finally:
        await restarted.close()

    assert len(turn.replies) == 1
    assert OBSERVATORY_VALUE in turn.replies[0]


async def test_unknown_sender_is_refused_without_side_effects(
    harness: LifecycleHarness,
) -> None:
    """(6) Owner isolation: an unknown Telegram user gets nothing and changes nothing."""
    before = await harness.counts()
    turn = await harness.send("hello, who are you?", sender_id=STRANGER_TELEGRAM_ID)
    after = await harness.counts()

    assert turn.replies == []
    assert after["events"] == before["events"]
    assert after["messages_in"] == before["messages_in"]
    assert after["messages_out"] == before["messages_out"]
    assert after["conversations"] == before["conversations"]
    assert after["auth_rejected"] == before["auth_rejected"] + 1

    async with harness.deps.session_factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "auth.rejected")
        )
        leaked = await session.scalar(
            select(func.count()).select_from(Message).where(Message.text == "hello, who are you?")
        )
    assert leaked == 0


async def test_duplicate_update_is_processed_once(harness: LifecycleHarness) -> None:
    """(7) The same Telegram message id delivered twice yields ONE event, ONE reply."""
    message_id = harness.next_message_id
    first = await harness.send("What is 9*9?", message_id=message_id)
    second = await harness.send("What is 9*9?", message_id=message_id)

    assert len(first.replies) == 1
    assert "81" in first.replies[0]
    assert second.replies == []
    assert await harness.event_count_for(message_id) == 1


async def test_replayed_event_is_not_processed_twice(harness: LifecycleHarness) -> None:
    """(8) The durable event claim makes a replay of a processed event a no-op."""
    turn = await harness.send("What is 8*8?")
    assert turn.event_id is not None
    assert len(turn.replies) == 1

    sends_before = len(harness.capture.sent)
    await handlers.process_event(harness.deps, turn.event_id)
    await handlers.process_event(harness.deps, turn.event_id)
    await harness.drain()

    assert len(harness.capture.sent) == sends_before

    async with harness.deps.session_factory() as session:
        statuses = (
            (
                await session.execute(
                    select(Event.status).where(Event.id == uuid.UUID(turn.event_id))
                )
            )
            .scalars()
            .all()
        )
    assert statuses == ["processed"]


@pytest.mark.parametrize("stage", ["calculator", "teach", "restart", "isolation", "idempotency"])
async def test_every_demo_stage_runs_on_a_disposable_db(tmp_path: Path, stage: str) -> None:
    """Smoke: the lead-executable demo stages stay runnable (no network needed)."""
    from apps import integration_demo

    workdir = tmp_path / stage
    workdir.mkdir()
    tree = integration_demo.LifecycleHarness(workdir / "demo.db")
    await tree.start()
    report = integration_demo.Report()
    try:
        if stage == "calculator":
            await integration_demo._stage_calculator(tree, report)
        elif stage == "teach":
            await integration_demo._stage_teach(tree, report)
        elif stage == "restart":
            # The restart stage asserts recovery of a value learned BEFORE it.
            await integration_demo._stage_teach(tree, report)
            tree = await integration_demo._stage_restart(tree, report, reset_schema=False)
        elif stage == "isolation":
            await integration_demo._stage_isolation(tree, report)
        else:
            await integration_demo._stage_idempotency(tree, report)
    finally:
        await tree.close()

    assert report.results, "stage produced no checks"
    assert report.failed == []
