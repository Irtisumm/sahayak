"""Single-process LITE MODE runner (SQLite + InlineQueue + poller + dispatcher).

Usage: ``python -m apps.run_lite`` — no Redis/Docker/Ollama required. The LLM
layer falls back to FakeLLM when no local/cloud model is available.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import structlog

from apps.telegram_poller import run_poller
from apps.worker import handlers
from core.config import Settings
from core.db.session import create_all
from core.deps import Deps
from core.gateway.outbox import dispatch_outbox as gateway_dispatch
from core.queue import InlineQueue
from core.security.constitution import verify_constitution

log = structlog.get_logger("apps.run_lite")


def lite_settings() -> Settings:
    Path("data").mkdir(parents=True, exist_ok=True)
    return Settings(
        database_url="sqlite+aiosqlite:///./data/sahayak.db",
        queue_backend="inline",
    )


async def dispatcher_loop(deps: Deps) -> None:
    while True:
        try:
            await gateway_dispatch(deps)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatcher.error")
        await asyncio.sleep(1.0)


async def _main() -> None:
    verify_constitution()
    settings = lite_settings()
    deps = Deps(settings)

    await create_all(deps.session_factory)

    if deps.settings.owner_telegram_id:
        async with deps.session_factory() as session:
            await deps.auth.ensure_owner(session, telegram_id=deps.settings.owner_telegram_id)
            await session.commit()

    # Inline queue backed by the real handlers, so lite mode exercises the same
    # process_event / dispatch_outbox code path as the arq worker.
    deps.queue = InlineQueue(
        {
            "process_event": lambda *, event_id: handlers.process_event(deps, event_id=event_id),
            "dispatch_outbox": lambda **kwargs: handlers.dispatch_outbox(deps),
        }
    )

    log.info(
        "lite.started",
        database=deps.settings.database_url,
        llm_mode=deps.settings.llm_mode,
        telegram_mode=deps.settings.telegram_mode,
    )
    await asyncio.gather(run_poller(deps), dispatcher_loop(deps))


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
