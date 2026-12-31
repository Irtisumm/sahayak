"""Single-process LITE MODE runner (SQLite + InlineQueue + poller + dispatcher).

Usage: ``python -m apps.run_lite`` — no Redis/Docker/Ollama required. The LLM
layer falls back to FakeLLM when no local/cloud model is available.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.scheduler_lite import build_scheduler_handler
from apps.telegram_poller import run_poller
from apps.worker import handlers
from core.config import Settings
from core.db.session import create_all
from core.deps import Deps
from core.gateway.outbox import dispatch_outbox as gateway_dispatch
from core.gateway.outbox import recover_abandoned_claims
from core.queue import InlineQueue
from core.scheduler.engine import SchedulerConfig, SchedulerEngine
from core.security.constitution import verify_constitution

log = structlog.get_logger("apps.run_lite")

_RUNTIME_STATUS_SCHEMA = "sahayak.phase06.runtime-status.v1"


def _configured_data_dir() -> Path:
    """Resolve the runtime data directory without changing the relative default.

    Railway sets ``SAHAYAK_LITE_DATA_DIR=/data/sahayak`` so the lock file and
    runtime status live on the persistent volume alongside the SQLite database.
    """
    configured = os.environ.get("SAHAYAK_LITE_DATA_DIR", "").strip()
    if not configured:
        return Path("data")
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        raise RuntimeError("SAHAYAK_LITE_DATA_DIR must be an absolute persistent path")
    return candidate


_DATA_DIR = _configured_data_dir()
_STATUS_FILE = _DATA_DIR / "runtime-status.json"
_HEARTBEAT_SECONDS = 15.0
_SHUTDOWN_TIMEOUT_SECONDS = 20.0
_POLLER_RESTART_SECONDS = 30.0
_DISPATCHER_RESTART_SECONDS = 1.0
_SCHEDULER_RESTART_SECONDS = 5.0


def lite_settings() -> Settings:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    configured = os.environ.get("DATABASE_URL", "").strip()
    if configured.startswith("sqlite"):
        database_url = configured
    elif _DATA_DIR == Path("data"):
        database_url = "sqlite+aiosqlite:///./data/sahayak.db"
    else:
        database_url = f"sqlite+aiosqlite:///{_DATA_DIR / 'sahayak.db'}"
    return Settings(database_url=database_url, queue_backend="inline")


_LOCK_FILE = _DATA_DIR / "sahayak.lock"
_POSIX_LOCK_HANDLE: TextIO | None = None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class RuntimeStatus:
    """Process-local operational snapshot; never holds credentials or message data."""

    def __init__(self) -> None:
        self.started_at = _utc_now_iso()
        self.heartbeat_at = self.started_at
        self.state = "starting"
        self.components: dict[str, dict[str, Any]] = {}

    def _entry(self, name: str) -> dict[str, Any]:
        return self.components.setdefault(name, {"running": False, "restarts": 0, "errors": 0})

    def component_running(self, name: str, running: bool) -> None:
        entry = self._entry(name)
        entry["running"] = running
        if running:
            entry["running_since"] = _utc_now_iso()

    def component_error(self, name: str) -> None:
        entry = self._entry(name)
        entry["errors"] = int(entry.get("errors", 0)) + 1

    def component_exited(self, name: str) -> None:
        entry = self._entry(name)
        entry["last_exit_at"] = _utc_now_iso()

    def component_restarted(self, name: str) -> None:
        entry = self._entry(name)
        entry["restarts"] = int(entry.get("restarts", 0)) + 1

    def dispatcher_tick(self, *, error: bool = False) -> None:
        entry = self.components.setdefault(
            "dispatcher", {"running": True, "restarts": 0, "errors": 0, "ticks": 0}
        )
        if error:
            entry["errors"] = int(entry.get("errors", 0)) + 1
        else:
            entry["ticks"] = int(entry.get("ticks", 0)) + 1
            entry["last_tick_at"] = _utc_now_iso()

    def snapshot(self) -> dict[str, Any]:
        self.heartbeat_at = _utc_now_iso()
        return {
            "schema": _RUNTIME_STATUS_SCHEMA,
            "service": "sahayak-lite",
            "pid": os.getpid(),
            "state": self.state,
            "started_at": self.started_at,
            "heartbeat_at": self.heartbeat_at,
            "components": {name: dict(entry) for name, entry in self.components.items()},
        }


def write_runtime_status(status: RuntimeStatus, path: Path | None = None) -> None:
    """Atomically replace the operational status JSON with private permissions."""
    target = path or _STATUS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = status.snapshot()
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        try:
            target.chmod(0o600)
        except OSError:
            pass
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


class SystemdWatchdog:
    """Optional ``sd_notify`` watchdog; a no-op unless the service manager sets it.

    Reads only the standard systemd variables ``NOTIFY_SOCKET``,
    ``WATCHDOG_USEC`` and ``WATCHDOG_PID`` so other supervisors remain free to
    replace it. No credentials or message data are ever sent.
    """

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        source = os.environ if env is None else env
        address = source.get("NOTIFY_SOCKET", "")
        watchdog_pid = source.get("WATCHDOG_PID", "")
        if watchdog_pid:
            try:
                if int(watchdog_pid) != os.getpid():
                    address = ""
            except ValueError:
                address = ""
        self._address = address
        self._watchdog_interval: float | None = None
        raw_usec = source.get("WATCHDOG_USEC", "")
        if address and raw_usec:
            try:
                usec = int(raw_usec)
            except ValueError:
                usec = 0
            if usec > 0:
                self._watchdog_interval = max(0.5, usec / 3_000_000.0)

    @property
    def enabled(self) -> bool:
        return bool(self._address)

    @property
    def heartbeat_interval(self) -> float:
        return self._watchdog_interval or _HEARTBEAT_SECONDS

    def notify(self, message: str) -> bool:
        if not self._address:
            return False
        address = ("\0" + self._address[1:]) if self._address.startswith("@") else self._address
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            return False
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
        except (OSError, AttributeError):
            return False
        try:
            sock.sendto(message.encode("utf-8"), address)
            return True
        except (OSError, ValueError):
            return False
        finally:
            sock.close()

    def ready(self) -> None:
        self.notify("READY=1")

    def keepalive(self) -> None:
        self.notify("WATCHDOG=1")

    def stopping(self) -> None:
        self.notify("STOPPING=1")


def _parse_lock_pid(raw: str) -> int | None:
    try:
        value = int(raw.strip() or "0")
    except ValueError:
        return None
    return value if value > 0 else None


def _acquire_posix_lock() -> Path | None:
    """Hold a kernel-released lock so a stale PID file cannot prevent recovery."""

    global _POSIX_LOCK_HANDLE
    fcntl = cast(Any, importlib.import_module("fcntl"))

    handle = _LOCK_FILE.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        other_pid = _parse_lock_pid(handle.read()) or 0
        handle.close()
        log.error(
            "lite.already_running",
            lock_file=str(_LOCK_FILE),
            pid=other_pid,
            own_pid=os.getpid(),
        )
        return None
    except Exception:
        handle.close()
        raise

    handle.seek(0)
    previous_pid = _parse_lock_pid(handle.read())
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    _POSIX_LOCK_HANDLE = handle
    log.info("lite.lock_acquired", lock_file=str(_LOCK_FILE), pid=os.getpid())
    if previous_pid is not None and previous_pid != os.getpid():
        log.warning(
            "lite.stale_lock_recovered",
            lock_file=str(_LOCK_FILE),
            stale_pid=previous_pid,
            pid=os.getpid(),
        )
    return _LOCK_FILE


def inspect_single_instance_lock(lock_file: Path | None = None) -> dict[str, Any]:
    """Fail-closed preflight for the entrypoint; never releases a live lock.

    On POSIX the same kernel ``flock`` used at startup proves ownership. A PID
    file left by a crashed/restarted container is truncated only while holding
    the lock, and is never unlinked (avoiding unlink/recreate races). A live
    owner keeps the lock and is reported so duplicate startup fails closed.
    Windows keeps its ``O_EXCL`` fail-closed marker behavior.
    """
    path = lock_file or _LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "posix":
        if path.exists():
            try:
                existing_pid = _parse_lock_pid(path.read_text(encoding="utf-8"))
            except OSError:
                existing_pid = None
            log.error(
                "lite.already_running",
                lock_file=str(path),
                pid=existing_pid or 0,
                own_pid=os.getpid(),
            )
            return {
                "ok": False,
                "status": "live_or_unverified",
                "holder_pid": existing_pid,
                "lock_file": str(path),
            }
        return {
            "ok": True,
            "status": "available",
            "holder_pid": None,
            "lock_file": str(path),
        }

    fcntl = cast(Any, importlib.import_module("fcntl"))
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        holder_pid = _parse_lock_pid(handle.read())
        handle.close()
        log.error(
            "lite.already_running",
            lock_file=str(path),
            pid=holder_pid or 0,
            own_pid=os.getpid(),
        )
        return {
            "ok": False,
            "status": "live",
            "holder_pid": holder_pid,
            "lock_file": str(path),
        }
    except Exception:
        handle.close()
        raise

    previous_pid: int | None
    try:
        handle.seek(0)
        previous_pid = _parse_lock_pid(handle.read())
        if previous_pid is not None:
            handle.seek(0)
            handle.truncate()
            handle.flush()
            log.warning(
                "lite.stale_lock_recovered",
                lock_file=str(path),
                stale_pid=previous_pid,
                pid=os.getpid(),
            )
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
    return {
        "ok": True,
        "status": "stale_recovered" if previous_pid is not None else "available",
        "holder_pid": previous_pid,
        "lock_file": str(path),
    }


def acquire_single_instance_lock() -> Path | None:
    """Acquire the process lock; return its PID file, or None if already held.

    Windows retains the accepted exclusive-create behavior. POSIX uses ``flock``
    so a crash or reboot releases ownership even though the PID file remains.
    """
    _LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        return _acquire_posix_lock()
    try:
        fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            other_pid = _parse_lock_pid(_LOCK_FILE.read_text(encoding="utf-8")) or 0
        except OSError:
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
    global _POSIX_LOCK_HANDLE
    if lock_file is None:
        return
    if _POSIX_LOCK_HANDLE is not None:
        fcntl = cast(Any, importlib.import_module("fcntl"))

        handle = _POSIX_LOCK_HANDLE
        _POSIX_LOCK_HANDLE = None
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
        # Keep the POSIX path in place. Unlinking after unlocking creates a race
        # where a second process locks the old inode and a third locks a new file.
        return
    try:
        lock_file.unlink()
    except OSError:
        log.warning("lite.lock_remove_failed", lock_file=str(lock_file))


async def _ensure_lite_schema(factory: async_sessionmaker[AsyncSession]) -> None:
    """Create/upgrade tables for LITE MODE.

    ``create_all`` creates missing tables but never ALTERs existing ones. Known
    additive drift is upgraded in place; an unrecognized legacy outbox fails
    closed because permanent owner data must never be rebuilt destructively.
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

        def _task_provider_selection_missing(sync_conn: Connection) -> bool:
            inspector = inspect(sync_conn)
            if not inspector.has_table("tasks"):
                return False
            return "provider_selection" not in {
                column["name"] for column in inspector.get_columns("tasks")
            }

        missing_task_provider_selection = await conn.run_sync(_task_provider_selection_missing)

        def _missing_provider_pricing_columns(sync_conn: Connection) -> list[tuple[str, str]]:
            inspector = inspect(sync_conn)
            if not inspector.has_table("provider_configs"):
                return []
            existing = {column["name"] for column in inspector.get_columns("provider_configs")}
            wanted = {
                "pricing_model": "TEXT NOT NULL DEFAULT 'token'",
                "fixed_cost_usd": "FLOAT",
                "included_input_tokens": "INTEGER",
                "included_output_tokens": "INTEGER",
            }
            return [(name, ddl) for name, ddl in wanted.items() if name not in existing]

        missing_provider_pricing_columns = await conn.run_sync(_missing_provider_pricing_columns)

        def _tasks_check_needs_rebuild(sync_conn: Connection) -> bool:
            """True when the durable tasks CHECK lacks the awaiting_input status.

            Production SQLite tables are born from ``create_all``, which never
            ALTERs existing tables, so the reviewed status widening (2026-12-22
            incident follow-up: a clean question-only worker run must record
            'awaiting_input', not 'failed') needs an in-place, idempotent
            rebuild that preserves every row and the rest of the DDL verbatim.
            """
            row = sync_conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'")
            ).fetchone()
            ddl = str(row[0]) if row else ""
            return bool(ddl) and "awaiting_input" not in ddl

        rebuild_tasks = await conn.run_sync(_tasks_check_needs_rebuild)

    if outdated:
        # Phase 6 makes this database permanent owner state. The historical Lite
        # rebuild was acceptable only for disposable development databases; never
        # discard an unknown production outbox during an unattended VPS restart.
        raise RuntimeError(
            "unsafe legacy Lite schema: outbox.locked_until is missing; "
            "preserve the database and apply a reviewed additive migration"
        )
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
        if missing_task_provider_selection:
            log.warning("lite.schema_migrate", table="tasks", column="provider_selection")

            async with factory() as session:
                conn = await session.connection()
                await conn.run_sync(
                    lambda sync_conn: sync_conn.execute(
                        text("ALTER TABLE tasks ADD COLUMN provider_selection JSON")
                    )
                )
                await session.commit()
        for column, ddl in missing_provider_pricing_columns:
            log.warning("lite.schema_migrate", table="provider_configs", column=column)

            async with factory() as session:
                conn = await session.connection()
                column_name = column
                ddl_text = ddl

                def _add_provider_column(
                    sync_conn: Connection,
                    /,
                    column_name: str = column_name,
                    ddl_text: str = ddl_text,
                ) -> None:
                    sync_conn.execute(
                        text(f"ALTER TABLE provider_configs ADD COLUMN {column_name} {ddl_text}")
                    )

                await conn.run_sync(_add_provider_column)
                await session.commit()
        if rebuild_tasks:
            log.warning("lite.schema_migrate", table="tasks", column="status:awaiting_input")

            def _rebuild_tasks_status_check() -> Callable[[Connection], None]:
                def _runner(c: Connection) -> None:
                    row = c.execute(
                        text(
                            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
                        )
                    ).fetchone()
                    ddl = str(row[0]) if row else ""
                    old_values = (
                        "'queued', 'planning', 'running', 'waiting_approval', "
                        "'verifying', 'succeeded', 'failed', 'cancelled'"
                    )
                    if not ddl or old_values not in ddl:
                        # Unknown DDL is never rewritten unattended (fail closed).
                        raise RuntimeError(
                            "unrecognized tasks table DDL; refusing to rebuild "
                            "the status CHECK constraint"
                        )
                    new_ddl = ddl.replace(old_values, old_values + ", 'awaiting_input'")
                    new_ddl = new_ddl.replace(
                        "CREATE TABLE tasks (", "CREATE TABLE tasks_migrated (", 1
                    )
                    columns = [str(part[1]) for part in c.execute(text("PRAGMA table_info(tasks)"))]
                    column_list = ", ".join(f'"{name}"' for name in columns)
                    c.execute(text("PRAGMA foreign_keys = OFF"))
                    try:
                        c.execute(text(new_ddl))
                        c.execute(
                            text(
                                f"INSERT INTO tasks_migrated ({column_list}) "
                                f"SELECT {column_list} FROM tasks"
                            )
                        )
                        c.execute(text("DROP TABLE tasks"))
                        c.execute(text("ALTER TABLE tasks_migrated RENAME TO tasks"))
                    finally:
                        c.execute(text("PRAGMA foreign_keys = ON"))

                return _runner

            async with factory() as session:
                conn = await session.connection()
                await conn.run_sync(_rebuild_tasks_status_check())
                await session.commit()
    await create_all(factory)


async def dispatcher_loop(deps: Deps, status: RuntimeStatus | None = None) -> None:
    while True:
        try:
            await gateway_dispatch(deps)
        except asyncio.CancelledError:
            raise
        except Exception:
            if status is not None:
                status.dispatcher_tick(error=True)
            log.exception("dispatcher.error")
        else:
            if status is not None:
                status.dispatcher_tick()
        await asyncio.sleep(1.0)


async def supervise_component(
    name: str,
    component: Callable[[], Awaitable[None]],
    stop_event: asyncio.Event,
    status: RuntimeStatus,
    *,
    restart_delay: float,
) -> None:
    """Restart a runtime component after an unexpected exit or exception."""
    while not stop_event.is_set():
        status.component_running(name, True)
        try:
            await component()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lite.component_failed", component=name)
            status.component_error(name)
        finally:
            status.component_running(name, False)
        if stop_event.is_set():
            return
        status.component_exited(name)
        log.warning("lite.component_exited", component=name, restart_in_seconds=restart_delay)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=restart_delay)
        except TimeoutError:
            status.component_restarted(name)
            continue
        return


async def heartbeat_loop(
    watchdog: SystemdWatchdog,
    status: RuntimeStatus,
    stop_event: asyncio.Event,
    *,
    status_file: Path | None = None,
    interval: float | None = None,
) -> None:
    """Ping the service manager watchdog and refresh the operational status file."""
    period = interval if interval is not None else watchdog.heartbeat_interval
    status_failure_logged = False
    while not stop_event.is_set():
        watchdog.keepalive()
        try:
            write_runtime_status(status, status_file)
            status_failure_logged = False
        except OSError as exc:
            if not status_failure_logged:
                log.warning("lite.status_write_failed", error_type=type(exc).__name__)
                status_failure_logged = True
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=period)
        except TimeoutError:
            continue
        return


def install_stop_handlers(stop_event: asyncio.Event) -> Callable[[], None]:
    """Install SIGINT/SIGTERM handlers so systemd stop cancels work gracefully."""
    loop = asyncio.get_running_loop()
    restored: list[tuple[int, Any]] = []

    def restore() -> None:
        for sig, previous in restored:
            if previous is None:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
            else:
                try:
                    signal.signal(sig, previous)
                except (OSError, ValueError):
                    pass

    def fallback_handler(_signum: int, _frame: Any) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                previous = signal.getsignal(sig)
                signal.signal(sig, fallback_handler)
            except (OSError, ValueError):
                continue
            restored.append((sig, previous))
        else:
            restored.append((sig, None))
    return restore


async def _cancel_tasks(tasks: Iterable[asyncio.Task[Any]], deadline: float) -> None:
    pending = [task for task in tasks if task is not asyncio.current_task() and not task.done()]
    for task in pending:
        task.cancel()
    if not pending:
        return
    remaining = max(0.05, deadline - time.monotonic())
    try:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=remaining)
    except TimeoutError:
        log.warning("lite.shutdown_component_timeout", pending=len(pending))
    except asyncio.CancelledError:
        pass


async def _run_shutdown_step(
    label: str, operation: Callable[[], Awaitable[Any]], deadline: float
) -> None:
    remaining = max(0.05, deadline - time.monotonic())
    try:
        await asyncio.wait_for(operation(), timeout=remaining)
    except TimeoutError:
        log.warning("lite.shutdown_timeout", operation=label)
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        log.warning("lite.shutdown_error", operation=label, error_type=type(exc).__name__)


async def _checkpoint_sqlite(bind: Any, deadline: float) -> None:
    """Fold WAL frames into the main SQLite file before closing on shutdown."""
    begin = getattr(bind, "begin", None)
    if not callable(begin):
        return
    url = str(getattr(bind, "url", ""))
    if url and "sqlite" not in url:
        return

    async def _run() -> None:
        async with begin() as connection:
            await connection.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))

    await _run_shutdown_step("sqlite_checkpoint", _run, deadline)


async def shutdown_runtime(
    *,
    deps: Deps | None,
    component_tasks: Iterable[asyncio.Task[Any]],
    status: RuntimeStatus,
    watchdog: SystemdWatchdog,
    stop_event: asyncio.Event | None = None,
    status_file: Path | None = None,
    shutdown_timeout_seconds: float = _SHUTDOWN_TIMEOUT_SECONDS,
) -> None:
    """Bounded graceful shutdown: cancel loops, release queued work, close I/O."""
    deadline = time.monotonic() + max(0.1, shutdown_timeout_seconds)
    if stop_event is not None:
        stop_event.set()
    status.state = "stopping"
    watchdog.stopping()
    log.info("lite.stopping")
    try:
        write_runtime_status(status, status_file)
    except OSError:
        pass
    await _cancel_tasks(component_tasks, deadline)
    if deps is not None:
        # Cancelling InlineQueue work lets process_event release its event claim
        # so the next restart can re-enqueue immediately instead of waiting out
        # the 600s event lease.
        await _run_shutdown_step("queue", deps.queue.close, deadline)
        # Background agent tasks own subprocesses that kill their process tree
        # on cancellation. Only these tracked tasks are cancelled; unrelated
        # tasks in the event loop are left alone.
        from apps.agent_tasks import _BACKGROUND_TASKS

        await _cancel_tasks(list(_BACKGROUND_TASKS), deadline)
        await _run_shutdown_step("deps", deps.close, deadline)
        try:
            bind = getattr(deps.session_factory, "kw", {}).get("bind")
        except (AttributeError, TypeError):
            bind = None
        if bind is not None:
            await _checkpoint_sqlite(bind, deadline)
        dispose = getattr(bind, "dispose", None)
        if callable(dispose):
            await _run_shutdown_step("database", dispose, deadline)
    status.state = "stopped"
    try:
        write_runtime_status(status, status_file)
    except OSError:
        pass


async def _main() -> None:
    lock_file = acquire_single_instance_lock()
    if lock_file is None:
        raise SystemExit(1)  # already running; message already logged
    status = RuntimeStatus()
    watchdog = SystemdWatchdog()
    stop_event = asyncio.Event()
    component_tasks: list[asyncio.Task[Any]] = []
    restore_signals: Callable[[], None] | None = None
    deps: Deps | None = None
    try:
        verify_constitution()
        settings = lite_settings()
        runtime_deps = Deps(settings)
        deps = runtime_deps

        await _ensure_lite_schema(runtime_deps.session_factory)

        if runtime_deps.settings.owner_telegram_id:
            async with runtime_deps.session_factory() as session:
                await runtime_deps.auth.ensure_owner(
                    session, telegram_id=runtime_deps.settings.owner_telegram_id
                )
                await session.commit()

        # Inline queue backed by the real handlers, so lite mode exercises the same
        # process_event / dispatch_outbox code path as the arq worker.
        runtime_deps.queue = InlineQueue(
            {
                "process_event": lambda *, event_id: handlers.process_event(
                    runtime_deps, event_id=event_id
                ),
                "dispatch_outbox": lambda **kwargs: handlers.dispatch_outbox(runtime_deps),
            }
        )

        # Single-instance lock is held: anything left in sending/running state
        # belongs to a dead process and can be reclaimed immediately.
        recovered = await recover_abandoned_claims(runtime_deps)
        recovered_tasks = 0
        try:
            from apps.task_recovery import find_interrupted, mark_interrupted

            for snapshot in await find_interrupted(runtime_deps, older_than_seconds=0):
                if await mark_interrupted(runtime_deps, snapshot.task_id):
                    recovered_tasks += 1
        except Exception:
            log.warning("lite.task_recovery_failed", exc_info=True)

        scheduler = SchedulerEngine(
            runtime_deps.session_factory,
            build_scheduler_handler(runtime_deps),
            SchedulerConfig.from_settings(settings),
            timezone=ZoneInfo(settings.local_timezone),
        )

        restore_signals = install_stop_handlers(stop_event)

        async def poller_component() -> None:
            await run_poller(runtime_deps)

        async def dispatcher_component() -> None:
            await dispatcher_loop(runtime_deps, status)

        component_tasks.append(
            asyncio.create_task(
                supervise_component(
                    "poller",
                    poller_component,
                    stop_event,
                    status,
                    restart_delay=_POLLER_RESTART_SECONDS,
                ),
                name="lite-poller",
            )
        )
        component_tasks.append(
            asyncio.create_task(
                supervise_component(
                    "dispatcher",
                    dispatcher_component,
                    stop_event,
                    status,
                    restart_delay=_DISPATCHER_RESTART_SECONDS,
                ),
                name="lite-dispatcher",
            )
        )
        if settings.sahayak_scheduler_enabled:

            async def scheduler_component() -> None:
                await scheduler.run()

            component_tasks.append(
                asyncio.create_task(
                    supervise_component(
                        "scheduler",
                        scheduler_component,
                        stop_event,
                        status,
                        restart_delay=_SCHEDULER_RESTART_SECONDS,
                    ),
                    name="lite-scheduler",
                )
            )
        else:
            log.info("scheduler.disabled")
        component_tasks.append(
            asyncio.create_task(
                heartbeat_loop(watchdog, status, stop_event),
                name="lite-heartbeat",
            )
        )

        status.state = "running"
        watchdog.ready()
        try:
            write_runtime_status(status)
        except OSError as exc:
            log.warning("lite.status_write_failed", error_type=type(exc).__name__)
        log.info(
            "lite.started",
            database=deps.settings.database_url,
            llm_mode=deps.settings.llm_mode,
            telegram_mode=deps.settings.telegram_mode,
            scheduler=settings.sahayak_scheduler_enabled,
            recovered_outbox_sending=recovered["outbox_sending"],
            recovered_events=recovered["events_claimed"],
            recovered_tasks=recovered_tasks,
        )
        await stop_event.wait()
    except asyncio.CancelledError:
        log.warning("lite.cancelled")
    finally:
        if restore_signals is not None:
            restore_signals()
        if deps is not None or component_tasks:
            await shutdown_runtime(
                deps=deps,
                component_tasks=component_tasks,
                status=status,
                watchdog=watchdog,
                stop_event=stop_event,
            )
        release_single_instance_lock(lock_file)


def main(argv: list[str] | None = None) -> int:
    """Run the Lite runtime, or inspect the single-instance lock for entrypoints."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m apps.run_lite")
    parser.add_argument(
        "--check-lock",
        action="store_true",
        help="Inspect/recover the single-instance lock and exit without starting",
    )
    parser.add_argument("--lock-file", default="", help="Explicit absolute lock file path")
    args = parser.parse_args(argv)
    if args.check_lock:
        lock_path = type(_LOCK_FILE)(args.lock_file).expanduser() if args.lock_file else None
        if args.lock_file and not os.path.isabs(args.lock_file):
            print(json.dumps({"ok": False, "error": "lock file must be absolute"}))
            return 2
        try:
            result = inspect_single_instance_lock(lock_path)
        except OSError:
            print(json.dumps({"ok": False, "error": "lock preflight filesystem error"}))
            return 2
        print(json.dumps(result, sort_keys=True))
        return 0 if result.get("ok") else 1
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
