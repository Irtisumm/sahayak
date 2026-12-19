"""Owner schedule management and durable triggers for the Lite runtime.

A trigger journals a normal ``UnifiedMessage`` through the existing inbox and
``InlineQueue``. It does not execute an agent itself: the scheduler task reaches
``queued`` only after the occurrence's inbox event is durable and re-enqueued.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.worker import handlers
from core.channels.schema import Sender, UnifiedMessage
from core.config import Settings
from core.db.models import Event, Schedule, User
from core.deps import Deps
from core.gateway import inbox
from core.queue import InlineQueue
from core.scheduler.engine import (
    ScheduledExecution,
    ScheduleHandler,
    SchedulerEngine,
    make_schedule,
)


def _owner_id(settings: Settings) -> str:
    owner = settings.owner_telegram_id.strip()
    if not owner:
        raise ValueError("OWNER_TELEGRAM_ID is required for schedules")
    return owner


def build_scheduler_handler(deps: Deps) -> ScheduleHandler:
    """Return the occurrence handler while keeping construction side-effect free."""

    async def handle(execution: ScheduledExecution) -> dict[str, Any]:
        owner = _owner_id(deps.settings)
        if execution.user_id is None:
            raise ValueError("schedule has no owner")

        # Telegram is the delivery channel, not a Telegram-API update payload.
        # The deterministic ID makes a crash after the inbox commit recoverable.
        channel_message_id = f"schedule:{execution.task_id}"
        message = UnifiedMessage(
            id=channel_message_id,
            channel="telegram",
            channel_message_id=channel_message_id,
            chat_id=owner,
            sender=Sender(channel_user_id=owner, display_name=deps.settings.owner_name),
            type="text",
            text=execution.goal,
            received_at=execution.due_at.replace(tzinfo=UTC),
            raw={
                "source": "scheduler",
                "schedule_id": execution.schedule_id,
                "task_id": execution.task_id,
                "due_at": execution.due_at.isoformat() + "Z",
            },
        )
        payload = message.model_dump(mode="json")

        async with deps.session_factory() as session:
            identity = await deps.auth.resolve_allowed_identity(session, "telegram", owner)
            if identity is None or identity.user_id != execution.user_id:
                raise PermissionError("schedule owner does not match the Telegram allowlist")

            event = await inbox.insert_event_idempotent(
                session, "telegram", channel_message_id, payload
            )
            duplicate = event is None
            if event is None:
                event = await session.scalar(
                    select(Event).where(
                        Event.channel == "telegram",
                        Event.channel_message_id == channel_message_id,
                    )
                )
                if event is None:  # defensive: a concurrent delete must not ack success
                    raise RuntimeError("scheduled event disappeared during recovery")
            else:
                conversation = await inbox.upsert_conversation(
                    session, "telegram", owner, identity.user_id
                )
                inbound = await inbox.insert_inbound_message(
                    session, conversation, message, event.id
                )
                inbound.task_id = execution.task_id
            assert event is not None
            await session.commit()
            event_id = str(event.id)

        # Re-enqueue even an existing event: the previous process may have crashed
        # after committing the inbox row but before InlineQueue.create_task().
        await deps.queue.enqueue("process_event", event_id=event_id)
        return {"event_id": event_id, "recovered": duplicate}

    return handle


def configure_inline_queue(deps: Deps) -> None:
    """Use the exact job functions registered by ``apps.run_lite``."""

    deps.queue = InlineQueue(
        {
            "process_event": lambda *, event_id: handlers.process_event(deps, event_id=event_id),
            "dispatch_outbox": lambda **kwargs: handlers.dispatch_outbox(deps),
        }
    )


async def _resolve_owner(deps: Deps) -> User:
    owner = _owner_id(deps.settings)
    async with deps.session_factory() as session:
        identity = await deps.auth.resolve_allowed_identity(session, "telegram", owner)
        if identity is None:
            raise ValueError("configured Telegram owner is not allowlisted")
        user = await session.get(User, identity.user_id)
        if user is None:
            raise ValueError("configured Telegram owner has no user row")
        return user


def _parse_run_at(value: str) -> datetime:
    candidate = value.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    parsed = datetime.fromisoformat(candidate)
    if parsed.tzinfo is None:
        raise ValueError("run_at must include a timezone offset or Z")
    return parsed.astimezone(UTC).replace(tzinfo=None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="add a schedule for the configured owner")
    when = add.add_mutually_exclusive_group(required=True)
    when.add_argument("--cron", help="five-field numeric cron in LOCAL_TIMEZONE")
    when.add_argument("--run-at", help="one-time ISO timestamp with timezone offset or Z")
    add.add_argument("--goal", required=True, help="request to submit to the normal agent path")
    sub.add_parser("list", help="list schedule metadata without personal message history")
    disable = sub.add_parser("disable", help="disable one owned schedule")
    disable.add_argument("schedule_id")
    sub.add_parser("run", help="run only the scheduler loop against the configured Lite DB")
    return parser


async def async_main(argv: list[str] | None = None) -> int:
    from apps import run_lite

    args = build_parser().parse_args(argv)
    settings = run_lite.lite_settings()
    deps = Deps(settings)
    await run_lite._ensure_lite_schema(deps.session_factory)
    if settings.owner_telegram_id:
        async with deps.session_factory() as session:
            await deps.auth.ensure_owner(session, telegram_id=settings.owner_telegram_id)
            await session.commit()
    configure_inline_queue(deps)
    try:
        if args.command == "add":
            owner = await _resolve_owner(deps)
            created_schedule = make_schedule(
                user_id=owner.id,
                goal=args.goal,
                cron=args.cron,
                run_at=_parse_run_at(args.run_at) if args.run_at else None,
                timezone=ZoneInfo(settings.local_timezone),
            )
            async with deps.session_factory() as session:
                session.add(created_schedule)
                await session.commit()
            print(
                json.dumps(
                    {
                        "id": created_schedule.id,
                        "next_run_at": created_schedule.next_run_at,
                    },
                    default=str,
                )
            )
            return 0
        if args.command == "list":
            owner = await _resolve_owner(deps)
            async with deps.session_factory() as session:
                rows = await session.scalars(
                    select(Schedule).where(Schedule.user_id == owner.id).order_by(Schedule.id)
                )
                print(
                    json.dumps(
                        [
                            {
                                "id": row.id,
                                "cron": row.cron,
                                "run_at": row.run_at,
                                "goal": row.goal,
                                "enabled": row.enabled,
                                "next_run_at": row.next_run_at,
                                "last_run_at": row.last_run_at,
                            }
                            for row in rows
                        ],
                        default=str,
                    )
                )
            return 0
        if args.command == "disable":
            owner = await _resolve_owner(deps)
            async with deps.session_factory() as session:
                schedule = await session.get(Schedule, args.schedule_id)
                if schedule is None or schedule.user_id != owner.id:
                    raise ValueError("owned schedule not found")
                schedule.enabled = False
                schedule.next_run_at = None
                await session.commit()
            print(json.dumps({"id": args.schedule_id, "enabled": False}))
            return 0

        from core.scheduler.engine import SchedulerConfig

        engine = SchedulerEngine(
            deps.session_factory,
            build_scheduler_handler(deps),
            SchedulerConfig.from_settings(settings),
            timezone=ZoneInfo(settings.local_timezone),
        )
        await engine.run()
        return 0
    finally:
        await deps.queue.close()
        await deps.close()


def main() -> None:
    try:
        raise SystemExit(asyncio.run(async_main()))
    except (ValueError, PermissionError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
