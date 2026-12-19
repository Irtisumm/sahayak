"""Durable cron/one-time triggers for the existing inbox/queue runtime.

No schema changes are required. A deterministic ``tasks`` row journals each
occurrence, while ``schedules.next_run_at`` doubles as the conditional lease.
The handler runs outside database transactions and must create an idempotent
inbox event using :class:`ScheduledExecution`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.db.models import Schedule, Task

if TYPE_CHECKING:
    from core.config import Settings

log = structlog.get_logger("core.scheduler")


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime) -> str:
    return f"{_naive_utc(value).isoformat()}Z"


def _parse_iso(value: str) -> datetime:
    return _naive_utc(datetime.fromisoformat(value.removesuffix("Z") + "+00:00"))


def _cron_field(expression: str, minimum: int, maximum: int) -> tuple[set[int], bool]:
    """Parse a numeric cron field with wildcard, list, range, and step support."""

    values: set[int] = set()
    wildcard = expression == "*"
    for item in expression.split(","):
        if not item:
            raise ValueError("empty cron list item")
        base, separator, raw_step = item.partition("/")
        if separator:
            if not raw_step.isdigit() or int(raw_step) == 0:
                raise ValueError("cron step must be a positive integer")
            step = int(raw_step)
        else:
            step = 1
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            raw_start, raw_end = base.split("-", 1)
            if not raw_start.isdigit() or not raw_end.isdigit():
                raise ValueError("cron bounds must be numeric")
            start, end = int(raw_start), int(raw_end)
        else:
            if not base.isdigit():
                raise ValueError("cron values must be numeric")
            start = end = int(base)
            if separator:
                end = maximum
        if start < minimum or end > maximum or start > end:
            raise ValueError(f"cron value outside {minimum}..{maximum}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError("cron field selects no values")
    return values, wildcard


@dataclass(frozen=True)
class CronExpression:
    minutes: set[int]
    hours: set[int]
    days: set[int]
    months: set[int]
    weekdays: set[int]
    day_restricted: bool
    weekday_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        parts = expression.split()
        if len(parts) != 5:
            raise ValueError("cron requires minute hour day-of-month month day-of-week")
        minutes, _ = _cron_field(parts[0], 0, 59)
        hours, _ = _cron_field(parts[1], 0, 23)
        days, day_wildcard = _cron_field(parts[2], 1, 31)
        months, _ = _cron_field(parts[3], 1, 12)
        raw_weekdays, weekday_wildcard = _cron_field(parts[4], 0, 7)
        weekdays = {0 if value == 7 else value for value in raw_weekdays}
        return cls(
            minutes=minutes,
            hours=hours,
            days=days,
            months=months,
            weekdays=weekdays,
            day_restricted=not day_wildcard,
            weekday_restricted=not weekday_wildcard,
        )

    def _date_matches(self, value: date) -> bool:
        if value.month not in self.months:
            return False
        day_matches = value.day in self.days
        weekday_matches = (value.weekday() + 1) % 7 in self.weekdays
        if self.day_restricted and self.weekday_restricted:
            return day_matches or weekday_matches
        return day_matches and weekday_matches

    def next_after(self, value: datetime, timezone: ZoneInfo) -> datetime:
        """Return the next matching naive-UTC minute, skipping DST-invalid times."""

        after = _naive_utc(value)
        local_after = after.replace(tzinfo=UTC).astimezone(timezone)
        start = local_after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        current_date = start.date()
        # Eight years covers the longest useful Gregorian leap-day cycle while
        # still failing closed on an impossible expression such as February 30.
        for offset in range(366 * 8):
            candidate_date = current_date + timedelta(days=offset)
            if self._date_matches(candidate_date):
                for hour in sorted(self.hours):
                    for minute in sorted(self.minutes):
                        local_candidate = datetime.combine(
                            candidate_date, time(hour=hour, minute=minute), tzinfo=timezone
                        )
                        utc_candidate = local_candidate.astimezone(UTC)
                        roundtrip = utc_candidate.astimezone(timezone)
                        if roundtrip.replace(tzinfo=None) != local_candidate.replace(tzinfo=None):
                            continue  # nonexistent local wall-clock time
                        naive_candidate = utc_candidate.replace(tzinfo=None)
                        if naive_candidate > after:
                            return naive_candidate
        raise ValueError("cron expression has no occurrence within eight years")


@dataclass(frozen=True)
class SchedulerConfig:
    enabled: bool = False
    poll_seconds: float = 5.0
    lease_seconds: float = 900.0
    retry_seconds: float = 30.0
    execution_timeout_seconds: float = 30.0
    max_attempts: int = 6

    def __post_init__(self) -> None:
        if not 0.1 <= self.poll_seconds <= 3600:
            raise ValueError("scheduler poll_seconds outside 0.1..3600")
        if not 5 <= self.lease_seconds <= 86400:
            raise ValueError("scheduler lease_seconds outside 5..86400")
        if not 1 <= self.retry_seconds <= 86400:
            raise ValueError("scheduler retry_seconds outside 1..86400")
        if not 1 <= self.execution_timeout_seconds <= 3600:
            raise ValueError("scheduler execution_timeout_seconds outside 1..3600")
        if not 1 <= self.max_attempts <= 100:
            raise ValueError("scheduler max_attempts outside 1..100")

    @classmethod
    def from_settings(cls, settings: Settings) -> SchedulerConfig:
        return cls(
            enabled=settings.sahayak_scheduler_enabled,
            poll_seconds=settings.sahayak_scheduler_poll_seconds,
            lease_seconds=settings.sahayak_scheduler_lease_seconds,
            retry_seconds=settings.sahayak_scheduler_retry_seconds,
            execution_timeout_seconds=settings.sahayak_scheduler_execution_timeout_seconds,
            max_attempts=settings.sahayak_scheduler_max_attempts,
        )


@dataclass(frozen=True)
class ScheduledExecution:
    schedule_id: str
    task_id: str
    user_id: uuid.UUID | None
    goal: str
    due_at: datetime
    lease_until: datetime
    attempts: int


ScheduleHandler = Callable[[ScheduledExecution], Awaitable[dict[str, Any]]]


def make_schedule(
    *,
    user_id: uuid.UUID,
    goal: str,
    cron: str | None = None,
    run_at: datetime | None = None,
    timezone: ZoneInfo,
    now: datetime | None = None,
) -> Schedule:
    """Validate and construct one owner schedule without opening a session."""

    clean_goal = goal.strip()
    if not clean_goal or len(clean_goal) > 4000:
        raise ValueError("goal must contain 1..4000 characters")
    if (cron is None) == (run_at is None):
        raise ValueError("exactly one of cron or run_at is required")
    current = _now() if now is None else _naive_utc(now)
    if cron is not None:
        next_run = CronExpression.parse(cron).next_after(current, timezone)
        normalized_run_at = None
    else:
        assert run_at is not None
        normalized_run_at = _naive_utc(run_at)
        if normalized_run_at <= current:
            raise ValueError("run_at must be in the future")
        next_run = normalized_run_at
    return Schedule(
        id=f"sch_{uuid.uuid4().hex}",
        user_id=user_id,
        cron=cron,
        run_at=normalized_run_at,
        goal=clean_goal,
        enabled=True,
        next_run_at=next_run,
    )


class SchedulerEngine:
    """Poll, lease, execute, and journal schedule occurrences."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        handler: ScheduleHandler,
        config: SchedulerConfig,
        *,
        timezone: ZoneInfo,
    ) -> None:
        self._sessions = session_factory
        self._handler = handler
        self._config = config
        self._timezone = timezone

    async def run(self) -> None:
        if not self._config.enabled:
            log.info("scheduler.disabled")
            return
        log.info("scheduler.started")
        while True:
            try:
                claimed = await self.poll_once()
                if not claimed:
                    await asyncio.sleep(self._config.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("scheduler.poll_failed", error=type(exc).__name__)
                await asyncio.sleep(self._config.poll_seconds)

    async def poll_once(self, now: datetime | None = None) -> bool:
        """Run at most one due occurrence; return whether one was claimed."""

        current = _now() if now is None else _naive_utc(now)
        execution = await self._claim_next(current)
        if execution is None:
            return False
        try:
            result = await asyncio.wait_for(
                self._handler(execution), timeout=self._config.execution_timeout_seconds
            )
        except asyncio.CancelledError:
            # The running task row and expiring lease survive for recovery.
            raise
        except Exception as exc:
            await self._handle_failure(execution, type(exc).__name__)
            return True
        await self._complete(execution, result)
        return True

    async def _claim_next(self, now: datetime) -> ScheduledExecution | None:
        async with self._sessions() as session:
            result = await session.execute(
                select(Schedule)
                .where(
                    Schedule.enabled.is_(True),
                    Schedule.next_run_at.is_not(None),
                    Schedule.next_run_at <= now,
                )
                .order_by(Schedule.next_run_at, Schedule.id)
                .limit(25)
            )
            schedules = list(result.scalars().all())
            for schedule in schedules:
                try:
                    claim = await self._claim_schedule(session, schedule, now)
                except ValueError as exc:
                    schedule.enabled = False
                    await session.commit()
                    log.error(
                        "scheduler.invalid_schedule",
                        schedule_id=schedule.id,
                        error=str(exc)[:120],
                    )
                    continue
                if claim is not None:
                    await session.commit()
                    return claim
            await session.commit()
        return None

    async def _claim_schedule(
        self, session: AsyncSession, schedule: Schedule, now: datetime
    ) -> ScheduledExecution | None:
        assert schedule.next_run_at is not None
        current_marker = _naive_utc(schedule.next_run_at)
        running = await session.execute(
            select(Task).where(Task.id.like(f"schedule:{schedule.id}:%"), Task.status == "running")
        )
        task = next(
            (
                candidate
                for candidate in running.scalars()
                if isinstance(candidate.plan, dict)
                and candidate.plan.get("lease_until") == _iso(current_marker)
            ),
            None,
        )
        if task is None:
            if schedule.cron is not None:
                # Validate the full next-occurrence calculation before leasing,
                # including impossible dates that merely parse as valid fields.
                CronExpression.parse(schedule.cron).next_after(now, self._timezone)
            due_at = current_marker
            task_id = self._task_id(schedule.id, due_at)
            task = await session.get(Task, task_id)
            if task is not None and task.status != "running":
                # A previous process journaled the occurrence but crashed before
                # advancing the schedule. Advance rather than emitting it twice.
                self._advance_schedule(schedule, due_at, now)
                return None
            new_task = task is None
            if task is None:
                task = Task(
                    id=task_id,
                    user_id=schedule.user_id,
                    goal=schedule.goal,
                    status="running",
                    result={},
                    started_at=now,
                    reply_channel="telegram",
                    token_usage={},
                )
            else:
                task.status = "running"
        else:
            new_task = False
            due_at = _parse_iso(str(task.plan["due_at"]))

        new_lease = now + timedelta(seconds=self._config.lease_seconds)
        claimed = await session.execute(
            update(Schedule)
            .where(
                Schedule.id == schedule.id,
                Schedule.enabled.is_(True),
                Schedule.next_run_at == current_marker,
            )
            .values(next_run_at=new_lease)
        )
        if getattr(claimed, "rowcount", 0) != 1:
            return None
        if new_task:
            session.add(task)
        plan = dict(task.plan or {})
        plan.update(
            {
                "schedule_id": schedule.id,
                "due_at": _iso(due_at),
                "lease_until": _iso(new_lease),
                "attempts": int(plan.get("attempts", 1)),
            }
        )
        task.plan = plan
        task.error = None
        await session.flush()
        return ScheduledExecution(
            schedule_id=schedule.id,
            task_id=task.id,
            user_id=schedule.user_id,
            goal=schedule.goal,
            due_at=due_at,
            lease_until=new_lease,
            attempts=int(plan["attempts"]),
        )

    @staticmethod
    def _task_id(schedule_id: str, due_at: datetime) -> str:
        return f"schedule:{schedule_id}:{_naive_utc(due_at).strftime('%Y%m%dT%H%M%S.%fZ')}"

    def _advance_schedule(self, schedule: Schedule, due_at: datetime, now: datetime) -> None:
        schedule.last_run_at = due_at
        if schedule.cron:
            schedule.next_run_at = CronExpression.parse(schedule.cron).next_after(
                now, self._timezone
            )
            schedule.enabled = True
        else:
            schedule.next_run_at = None
            schedule.enabled = False

    async def _complete(self, execution: ScheduledExecution, result: dict[str, Any]) -> None:
        async with self._sessions() as session:
            task = await session.get(Task, execution.task_id)
            schedule = await session.get(Schedule, execution.schedule_id)
            if task is None or schedule is None or task.status != "running":
                return
            if schedule.next_run_at != execution.lease_until:
                return
            task.status = "queued"
            task.result = {
                "schedule_id": execution.schedule_id,
                "due_at": _iso(execution.due_at),
                **result,
            }
            task.finished_at = _now()
            self._advance_schedule(schedule, execution.due_at, _now())
            await session.commit()
            log.info(
                "scheduler.occurrence_queued",
                schedule_id=execution.schedule_id,
                task_id=execution.task_id,
                attempts=execution.attempts,
            )

    async def _handle_failure(self, execution: ScheduledExecution, error_type: str) -> None:
        async with self._sessions() as session:
            task = await session.get(Task, execution.task_id)
            schedule = await session.get(Schedule, execution.schedule_id)
            if task is None or schedule is None or task.status != "running":
                return
            if schedule.next_run_at != execution.lease_until:
                return
            plan = dict(task.plan or {})
            if execution.attempts >= self._config.max_attempts:
                task.status = "failed"
                task.error = {"type": error_type, "attempts": execution.attempts}
                task.finished_at = _now()
                self._advance_schedule(schedule, execution.due_at, _now())
                log.error(
                    "scheduler.occurrence_failed",
                    schedule_id=execution.schedule_id,
                    task_id=execution.task_id,
                    error=error_type,
                    attempts=execution.attempts,
                )
            else:
                retry_at = _now() + timedelta(seconds=self._config.retry_seconds)
                plan["attempts"] = execution.attempts + 1
                plan["lease_until"] = _iso(retry_at)
                task.plan = plan
                task.error = {"type": error_type, "attempts": execution.attempts}
                schedule.next_run_at = retry_at
                log.warning(
                    "scheduler.occurrence_retry",
                    schedule_id=execution.schedule_id,
                    task_id=execution.task_id,
                    error=error_type,
                    attempts=execution.attempts,
                )
            await session.commit()


__all__ = [
    "CronExpression",
    "ScheduleHandler",
    "ScheduledExecution",
    "SchedulerConfig",
    "SchedulerEngine",
    "make_schedule",
]
