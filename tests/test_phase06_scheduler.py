"""Durability and integration gates for scheduled Lite occurrences."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from apps.scheduler_lite import build_scheduler_handler, configure_inline_queue
from core.db.models import Event, Message, Outbox, Schedule, Task, User
from core.deps import Deps
from core.queue import InlineQueue
from core.scheduler import engine as engine_module
from core.scheduler.engine import (
    CronExpression,
    ScheduledExecution,
    SchedulerConfig,
    SchedulerEngine,
    make_schedule,
)
from tests.conftest import OWNER_ID, SpyingQueue, bootstrap_owner

UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2027, 1, 1, 0, 0)


def _config(**overrides: Any) -> SchedulerConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "poll_seconds": 0.1,
        "lease_seconds": 5,
        "retry_seconds": 1,
        "execution_timeout_seconds": 2,
        "max_attempts": 3,
    }
    values.update(overrides)
    return SchedulerConfig(**values)


async def _add_schedule(
    deps: Deps, *, cron: str | None = None, run_at: datetime | None = None
) -> Schedule:
    async with deps.session_factory() as session:
        identity = await deps.auth.resolve_allowed_identity(session, "telegram", OWNER_ID)
        assert identity is not None
        schedule = make_schedule(
            user_id=identity.user_id,
            goal="What is 6*7?",
            cron=cron,
            run_at=run_at,
            timezone=UTC_ZONE,
            now=NOW,
        )
        session.add(schedule)
        await session.commit()
        return schedule


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("*/15 * * * *", {0, 15, 30, 45}),
        ("1,2,10-12 * * * *", {1, 2, 10, 11, 12}),
        ("5/20 * * * *", {5, 25, 45}),
    ],
)
def test_cron_fields(expression: str, expected: set[int]) -> None:
    assert CronExpression.parse(expression).minutes == expected


@pytest.mark.parametrize("expression", ["* * * *", "*/0 * * * *", "60 * * * *", "* * * * MON"])
def test_invalid_cron_is_refused(expression: str) -> None:
    with pytest.raises(ValueError):
        CronExpression.parse(expression)


def test_impossible_cron_calendar_date_is_refused() -> None:
    with pytest.raises(ValueError, match="no occurrence"):
        CronExpression.parse("* * 30 2 *").next_after(NOW, UTC_ZONE)


def test_cron_next_occurrence_handles_weekday_or_day_and_dst() -> None:
    # Standard cron: restricted day-of-month OR restricted day-of-week.
    cron = CronExpression.parse("0 0 13 * 1")
    assert cron.next_after(datetime(2027, 1, 1), UTC_ZONE) == datetime(2027, 1, 4)
    dhaka = ZoneInfo("Asia/Dhaka")
    nine_am = CronExpression.parse("0 9 * * *")
    assert nine_am.next_after(datetime(2027, 1, 1, 0, 0), dhaka) == datetime(2027, 1, 1, 3, 0)
    # A nonexistent spring-forward wall time is skipped, not emitted as a lie.
    eastern = ZoneInfo("America/New_York")
    nightly = CronExpression.parse("30 2 * * *")
    assert nightly.next_after(datetime(2027, 3, 14, 4, 0), eastern) == datetime(2027, 3, 15, 6, 30)


def test_make_schedule_requires_exactly_one_trigger() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        make_schedule(user_id=uuid.uuid4(), goal="test", timezone=UTC_ZONE, now=NOW)
    with pytest.raises(ValueError, match="exactly one"):
        make_schedule(
            user_id=uuid.uuid4(),
            goal="test",
            cron="* * * * *",
            run_at=NOW + timedelta(minutes=1),
            timezone=UTC_ZONE,
            now=NOW,
        )
    with pytest.raises(ValueError, match="future"):
        make_schedule(user_id=uuid.uuid4(), goal="test", run_at=NOW, timezone=UTC_ZONE, now=NOW)


async def test_one_time_occurrence_is_queued_once(
    fake_deps: Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_owner(fake_deps)
    due = NOW + timedelta(minutes=1)
    schedule = await _add_schedule(fake_deps, run_at=due)
    monkeypatch.setattr(engine_module, "_now", lambda: due)
    calls: list[ScheduledExecution] = []

    async def handler(execution: ScheduledExecution) -> dict[str, Any]:
        calls.append(execution)
        return {"event_id": str(uuid.uuid4()), "recovered": False}

    engine = SchedulerEngine(fake_deps.session_factory, handler, _config(), timezone=UTC_ZONE)
    assert await engine.poll_once(due)
    assert not await engine.poll_once(due + timedelta(minutes=2))

    async with fake_deps.session_factory() as session:
        task = await session.get(Task, calls[0].task_id)
        stored = await session.get(Schedule, schedule.id)
        assert task is not None and task.status == "queued"
        assert stored is not None and stored.enabled is False
        assert stored.next_run_at is None and stored.last_run_at == due
        assert await session.scalar(select(func.count()).select_from(Task)) == 1


async def test_recurring_occurrence_coalesces_missed_minutes(
    fake_deps: Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_owner(fake_deps)
    schedule = await _add_schedule(fake_deps, cron="* * * * *")
    due = schedule.next_run_at
    assert due is not None
    late = due + timedelta(hours=2, seconds=3)
    monkeypatch.setattr(engine_module, "_now", lambda: late)

    async def handler(_execution: ScheduledExecution) -> dict[str, Any]:
        return {"event_id": str(uuid.uuid4())}

    engine = SchedulerEngine(fake_deps.session_factory, handler, _config(), timezone=UTC_ZONE)
    assert await engine.poll_once(due)
    async with fake_deps.session_factory() as session:
        stored = await session.get(Schedule, schedule.id)
        assert stored is not None and stored.last_run_at == due
        assert stored.next_run_at is not None and stored.next_run_at > late
        assert stored.next_run_at.second == 0


async def test_crash_reclaim_reuses_original_occurrence_id(
    fake_deps: Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_owner(fake_deps)
    due = NOW + timedelta(minutes=1)
    schedule = await _add_schedule(fake_deps, run_at=due)
    monkeypatch.setattr(engine_module, "_now", lambda: due)

    async def crash(_execution: ScheduledExecution) -> dict[str, Any]:
        raise asyncio.CancelledError

    engine = SchedulerEngine(fake_deps.session_factory, crash, _config(), timezone=UTC_ZONE)
    with pytest.raises(asyncio.CancelledError):
        await engine.poll_once(due)
    first = await engine._claim_next(due + timedelta(seconds=2))
    assert first is None  # live lease: no duplicate while the old worker may still run

    recovered: list[ScheduledExecution] = []

    async def succeed(execution: ScheduledExecution) -> dict[str, Any]:
        recovered.append(execution)
        return {"event_id": str(uuid.uuid4())}

    engine._handler = succeed
    after_lease = due + timedelta(seconds=6)
    assert await engine.poll_once(after_lease)
    assert recovered[0].task_id == engine._task_id(schedule.id, due)
    assert recovered[0].due_at == due
    async with fake_deps.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        task = await session.get(Task, recovered[0].task_id)
        assert task is not None and task.status == "queued"


async def test_handler_failures_are_bounded_and_sanitized(
    fake_deps: Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_owner(fake_deps)
    due = NOW + timedelta(minutes=1)
    await _add_schedule(fake_deps, run_at=due)
    monkeypatch.setattr(engine_module, "_now", lambda: due)
    attempts = 0

    async def fail(_execution: ScheduledExecution) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("sensitive provider response must not be journaled")

    engine = SchedulerEngine(
        fake_deps.session_factory, fail, _config(max_attempts=2), timezone=UTC_ZONE
    )
    assert await engine.poll_once(due)
    monkeypatch.setattr(engine_module, "_now", lambda: due + timedelta(seconds=2))
    assert await engine.poll_once(due + timedelta(seconds=2))
    assert attempts == 2
    async with fake_deps.session_factory() as session:
        task = await session.scalar(select(Task))
        assert task is not None and task.status == "failed"
        assert task.error == {"type": "RuntimeError", "attempts": 2}
        assert "sensitive" not in str(task.error)


async def test_scheduler_handler_is_idempotent_before_queue(fake_deps: Deps) -> None:
    await bootstrap_owner(fake_deps)
    queue = SpyingQueue()
    fake_deps.queue = queue
    async with fake_deps.session_factory() as session:
        owner = await session.scalar(select(User))
        assert owner is not None
        execution = ScheduledExecution(
            schedule_id="sch_test",
            task_id="schedule:sch_test:20270101T000000.000000Z",
            user_id=owner.id,
            goal="What is 6*7?",
            due_at=NOW,
            lease_until=NOW + timedelta(seconds=5),
            attempts=1,
        )
    handler = build_scheduler_handler(fake_deps)
    first = await handler(execution)
    second = await handler(execution)
    assert first["event_id"] == second["event_id"]
    assert first["recovered"] is False and second["recovered"] is True
    assert len(queue.enqueued) == 2  # recovery deliberately re-enqueues the same event
    async with fake_deps.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 1
        message = await session.scalar(select(Message))
        assert message is not None and message.task_id == execution.task_id
        event = await session.scalar(select(Event))
        assert event is not None and event.payload["raw"]["source"] == "scheduler"
        assert "update_id" not in event.payload


async def test_scheduler_handler_refuses_owner_mismatch(fake_deps: Deps) -> None:
    await bootstrap_owner(fake_deps)
    queue = SpyingQueue()
    fake_deps.queue = queue
    execution = ScheduledExecution(
        schedule_id="sch_other",
        task_id="schedule:sch_other:20270101T000000.000000Z",
        user_id=uuid.uuid4(),
        goal="must not run",
        due_at=NOW,
        lease_until=NOW + timedelta(seconds=5),
        attempts=1,
    )
    with pytest.raises(PermissionError):
        await build_scheduler_handler(fake_deps)(execution)
    assert queue.enqueued == []
    async with fake_deps.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 0


async def test_scheduled_event_runs_real_process_event_and_outbox(
    fake_deps: Deps, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bootstrap_owner(fake_deps)
    configure_inline_queue(fake_deps)
    due = NOW + timedelta(minutes=1)
    await _add_schedule(fake_deps, run_at=due)
    monkeypatch.setattr(engine_module, "_now", lambda: due)
    engine = SchedulerEngine(
        fake_deps.session_factory,
        build_scheduler_handler(fake_deps),
        _config(),
        timezone=UTC_ZONE,
    )
    assert await engine.poll_once(due)
    queue = fake_deps.queue
    assert isinstance(queue, InlineQueue)
    for _ in range(10):
        tasks = list(getattr(queue, "_tasks", ()))
        if not tasks:
            break
        await asyncio.gather(*tasks)
    async with fake_deps.session_factory() as session:
        event = await session.scalar(select(Event))
        assert event is not None and event.status == "processed"
        outbound = await session.scalar(select(Outbox))
        assert outbound is not None and outbound.status == "sent"
        assert "42" in outbound.payload["text"]
        scheduled_task = await session.scalar(select(Task))
        assert scheduled_task is not None and scheduled_task.status == "queued"
