"""arq worker (production queue consumer).

Job names are the function names below, so the gateway's
``queue.enqueue("process_event", event_id=…)`` and
``queue.enqueue("dispatch_outbox")`` map here directly.
"""

from __future__ import annotations

from typing import Any, ClassVar

import structlog
from arq import cron
from arq.connections import RedisSettings

from apps.worker import handlers
from core.config import Settings, get_settings
from core.deps import Deps
from core.security.constitution import verify_constitution

log = structlog.get_logger("apps.worker")


async def process_event(ctx: dict[str, Any], event_id: str) -> None:
    await handlers.process_event(ctx["deps"], event_id=event_id)


async def dispatch_outbox(ctx: dict[str, Any]) -> int:
    return await handlers.dispatch_outbox(ctx["deps"])


async def ping_job(ctx: dict[str, Any]) -> str:
    return await handlers.ping_job(ctx["deps"])


async def _startup(ctx: dict[str, Any]) -> None:
    verify_constitution()
    settings = get_settings()
    deps = Deps(settings)
    if settings.owner_telegram_id:
        async with deps.session_factory() as session:
            await deps.auth.ensure_owner(session, telegram_id=settings.owner_telegram_id)
            await session.commit()
    ctx["deps"] = deps
    log.info("worker.started", queue=settings.queue_backend, mode=settings.telegram_mode)


async def _shutdown(ctx: dict[str, Any]) -> None:
    deps = ctx.get("deps")
    if deps is not None:
        await deps.close()
    log.info("worker.stopped")


class WorkerSettings:
    settings: Settings = get_settings()
    redis_settings: RedisSettings = RedisSettings.from_dsn(settings.redis_url)
    functions: ClassVar[list] = [process_event, dispatch_outbox, ping_job]
    cron_jobs: ClassVar[list] = [
        cron(ping_job, minute=set(range(60))),  # heartbeat
        cron(dispatch_outbox, second={i for i in range(0, 60, 5)}),  # outbox safety net
    ]
    on_startup = _startup
    on_shutdown = _shutdown
