"""Single-process LITE MODE runner (SQLite + InlineQueue + poller + dispatcher).

Usage: ``python -m apps.run_lite`` — no Redis/Docker/Ollama required. The LLM
layer falls back to FakeLLM when no local/cloud model is available.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import structlog
from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.telegram_poller import run_poller
from apps.worker import handlers
from core.config import Settings
from core.db.base import Base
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


_LOCK_FILE = Path("data") / "sahayak.lock"


def acquire_single_instance_lock() -> Path | None:
    """Create ``data/sahayak.lock`` atomically; return it, or None if held.

    A second instance must not start: if the lock already exists and belongs to
    a different PID we log a clear message and return None so the caller exits.
    """
    try:
        fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            other_pid = int(_LOCK_FILE.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            other_pid = 0
        if other_pid != os.getpid():
            log.error(
                "lite.already_running",
                lock_file=str(_LOCK_FILE),
                pid=other_pid,
                own_pid=os.getpid(),
            )
        else:
            log.error("lite.lock_exists", lock_file=str(_LOCK_FILE))
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    log.info("lite.lock_acquired", lock_file=str(_LOCK_FILE), pid=os.getpid())
    return _LOCK_FILE


def release_single_instance_lock(lock_file: Path | None) -> None:
    if lock_file is None:
        return
    try:
        lock_file.unlink()
    except OSError:
        log.warning("lite.lock_remove_failed", lock_file=str(lock_file))


async def _ensure_lite_schema(factory: async_sessionmaker[AsyncSession]) -> None:
    """Create/upgrade tables for LITE MODE.

    ``create_all`` creates missing tables but never ALTERs existing ones, so a
    Lite DB from an older step is upgraded in place: the outbox rebuilding fix
    plus a lightweight column drift migration for ``user_prefs`` provenance.
    """
    async with factory() as session:
        conn = await session.connection()

        def _outbox_missing_locked_until(sync_conn: Connection) -> bool:
            insp = inspect(sync_conn)
            if not insp.has_table("outbox"):
                return False
            columns = {c["name"] for c in insp.get_columns("outbox")}
            return "locked_until" not in columns

        outdated = await conn.run_sync(_outbox_missing_locked_until)

        def _missing_drift_columns(sync_conn: Connection) -> list[tuple[str, str]]:
            """Column drift for Phase 01/01B: (table, column) pairs to ALTER in."""
            insp = inspect(sync_conn)
            plan: list[tuple[str, str]] = []
            wanted = {
                "user_prefs": ("source_text", "confidence", "forgotten_before_at"),
                "events": ("claim_token", "claimed_at"),
            }
            for table, cols in wanted.items():
                if not insp.has_table(table):
                    continue
                existing = {c["name"] for c in insp.get_columns(table)}
                plan.extend((table, col) for col in cols if col not in existing)
            return plan

        drift_cols = await conn.run_sync(_missing_drift_columns)

    if outdated:
        log.warning("lite.schema_rebuild", reason="outbox.locked_until missing; rebuilding")
        engine = factory.kw["bind"]
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    else:
        for table, col in drift_cols:
            log.warning("lite.schema_migrate", table=table, column=col)

            def _add_column(
                _table: str = table, _column: str = col
            ) -> Callable[[Connection], None]:
                def _runner(c: Connection) -> None:
                    c.execute(text(f"ALTER TABLE {_table} ADD COLUMN {_column} TEXT"))

                return _runner

            async with factory() as session:
                conn = await session.connection()
                await conn.run_sync(_add_column())
                await session.commit()
    await create_all(factory)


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
    lock_file = acquire_single_instance_lock()
    if lock_file is None:
        raise SystemExit(1)  # already running; message already logged
    try:
        verify_constitution()
        settings = lite_settings()
        deps = Deps(settings)

        await _ensure_lite_schema(deps.session_factory)

        if deps.settings.owner_telegram_id:
            async with deps.session_factory() as session:
                await deps.auth.ensure_owner(session, telegram_id=deps.settings.owner_telegram_id)
                await session.commit()

        # Inline queue backed by the real handlers, so lite mode exercises the same
        # process_event / dispatch_outbox code path as the arq worker.
        deps.queue = InlineQueue(
            {
                "process_event": lambda *, event_id: handlers.process_event(
                    deps, event_id=event_id
                ),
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
    finally:
        release_single_instance_lock(lock_file)


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
