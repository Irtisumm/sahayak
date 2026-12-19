"""Offline durability/recovery tests for the Lite runtime and outbox claims."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from apps import run_lite
from core.config import Settings
from core.db import models as _models  # noqa: F401  # register every table
from core.db.base import Base
from core.db.models import Event, Outbox
from core.db.session import build_engine
from core.deps import Deps
from core.gateway.outbox import (
    _renew_claim,
    _try_claim,
    dispatch_outbox,
    recover_abandoned_claims,
)
from tests.conftest import SpyingQueue


def _naive_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def test_startup_recovery_reclaims_abandoned_outbox_and_event_claims(
    fake_deps: Deps, mock: Any
) -> None:
    deps = fake_deps
    spy = SpyingQueue()
    deps.queue = spy
    now = _naive_now()
    async with deps.session_factory() as session:
        pending_event = Event(
            channel="telegram",
            channel_message_id="recover-pending",
            payload={"text": "must survive"},
            status="pending",
            claim_token="dead-process-token",
            claimed_at=now,
        )
        processed_event = Event(
            channel="telegram",
            channel_message_id="recover-processed",
            payload={"text": "done"},
            status="processed",
            claim_token="unexpected-legacy-token",
            claimed_at=now,
        )
        outbox = Outbox(
            channel="telegram",
            chat_id="1",
            payload={"text": "after restart"},
            dedupe_key="recover-outbox",
            status="sending",
            locked_until=now + timedelta(seconds=300),
        )
        session.add_all([pending_event, processed_event, outbox])
        await session.commit()
        pending_id, processed_id, outbox_id = pending_event.id, processed_event.id, outbox.id

    counts = await recover_abandoned_claims(deps)
    assert counts == {"outbox_sending": 1, "events_claimed": 1}

    async with deps.session_factory() as session:
        stored_outbox = await session.get(Outbox, outbox_id)
        stored_pending = await session.get(Event, pending_id)
        stored_processed = await session.get(Event, processed_id)
        assert stored_outbox is not None
        assert stored_outbox.status == "pending"
        assert stored_outbox.locked_until is None
        assert stored_pending is not None
        assert stored_pending.claim_token is None and stored_pending.claimed_at is None
        assert stored_processed is not None
        assert stored_processed.claim_token == "unexpected-legacy-token"

    # The normal dispatcher immediately re-enqueues the released event and
    # sends the recovered outbox row; no payload was dropped by startup recovery.
    sent = await dispatch_outbox(deps)
    assert sent == 1
    assert len(mock.sent) == 1
    assert [name for name, _kwargs in spy.enqueued] == ["process_event"]
    assert spy.enqueued[0][1]["event_id"] == str(pending_id)


async def test_expired_or_null_outbox_lease_is_recovered(fake_deps: Deps) -> None:
    deps = fake_deps
    async with deps.session_factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id="1",
                payload={"text": "null lease"},
                dedupe_key="null-lease",
                status="sending",
                locked_until=None,
            )
        )
        await session.commit()

    assert await dispatch_outbox(deps) == 1

    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox).where(Outbox.dedupe_key == "null-lease"))
        assert row is not None and row.status == "sent"


async def test_pending_outbox_with_null_next_try_is_dispatched(fake_deps: Deps) -> None:
    deps = fake_deps
    async with deps.session_factory() as session:
        row = Outbox(
            channel="telegram",
            chat_id="1",
            payload={"text": "no schedule timestamp"},
            dedupe_key="null-next-try",
            status="pending",
        )
        session.add(row)
        await session.commit()
        row_id = row.id
        await session.execute(
            text("UPDATE outbox SET next_try_at = NULL WHERE id = :id"), {"id": row_id}
        )
        await session.commit()

    assert await dispatch_outbox(deps) == 1
    async with deps.session_factory() as session:
        stored = await session.get(Outbox, row_id)
        assert stored is not None and stored.status == "sent"


async def test_claim_renewal_requires_matching_lease_ownership(fake_deps: Deps) -> None:
    deps = fake_deps
    async with deps.session_factory() as session:
        row = Outbox(
            channel="telegram",
            chat_id="1",
            payload={"text": "claim"},
            dedupe_key="claim-owner",
            status="pending",
        )
        session.add(row)
        await session.commit()
        row_id = row.id

    async with deps.session_factory() as session:
        claimed_until = await _try_claim(session, row_id)
        await session.commit()
    assert claimed_until is not None

    other_lease = _naive_now() + timedelta(seconds=99)
    async with deps.session_factory() as session:
        await session.execute(
            update(Outbox).where(Outbox.id == row_id).values(locked_until=other_lease)
        )
        await session.commit()

    assert await _renew_claim(deps, row_id, claimed_until) is False
    assert await _renew_claim(deps, row_id, other_lease) is True
    async with deps.session_factory() as session:
        stored = await session.get(Outbox, row_id)
        assert stored is not None and stored.status == "sending"


class _FakeSocket:
    def __init__(self, sink: list[tuple[bytes, Any]]) -> None:
        self.sink = sink
        self.closed = False

    def sendto(self, data: bytes, address: Any) -> int:
        self.sink.append((data, address))
        return len(data)

    def close(self) -> None:
        self.closed = True


class _FakeSocketModule(ModuleType):
    AF_UNIX = 1
    SOCK_DGRAM = 2

    def __init__(self, sink: list[tuple[bytes, Any]]) -> None:
        super().__init__("socket")
        self.sink = sink
        self.created: list[tuple[int, int, _FakeSocket]] = []

    def socket(self, family: int, kind: int) -> _FakeSocket:
        sock = _FakeSocket(self.sink)
        self.created.append((family, kind, sock))
        return sock


def test_systemd_watchdog_notifies_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink: list[tuple[bytes, Any]] = []
    fake_module = _FakeSocketModule(sink)
    monkeypatch.setattr(run_lite, "socket", fake_module)

    watchdog = run_lite.SystemdWatchdog(
        {"NOTIFY_SOCKET": "/run/systemd/notify", "WATCHDOG_USEC": "6000000"}
    )
    assert watchdog.enabled is True
    assert watchdog.heartbeat_interval == pytest.approx(2.0)
    watchdog.ready()
    watchdog.keepalive()
    watchdog.stopping()
    assert sink == [
        (b"READY=1", "/run/systemd/notify"),
        (b"WATCHDOG=1", "/run/systemd/notify"),
        (b"STOPPING=1", "/run/systemd/notify"),
    ]
    assert all(sock.closed for _family, _kind, sock in fake_module.created)

    disconnected = run_lite.SystemdWatchdog({})
    assert disconnected.enabled is False
    assert disconnected.notify("READY=1") is False
    assert disconnected.heartbeat_interval == run_lite._HEARTBEAT_SECONDS

    other_pid = run_lite.SystemdWatchdog(
        {
            "NOTIFY_SOCKET": "/run/systemd/notify",
            "WATCHDOG_USEC": "3000000",
            "WATCHDOG_PID": str(os.getpid() + 1),
        }
    )
    assert other_pid.enabled is False
    assert other_pid.notify("READY=1") is False
    assert len(fake_module.created) == 3


def test_systemd_watchdog_supports_abstract_socket_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink: list[tuple[bytes, Any]] = []
    monkeypatch.setattr(run_lite, "socket", _FakeSocketModule(sink))
    watchdog = run_lite.SystemdWatchdog({"NOTIFY_SOCKET": "@sahayak-watchdog"})
    assert watchdog.notify("WATCHDOG=1") is True
    assert sink == [(b"WATCHDOG=1", "\0sahayak-watchdog")]


def test_runtime_status_is_atomic_private_and_never_contains_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "canary-telegram-secret-value"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", canary)
    status_path = tmp_path / "state" / "runtime-status.json"
    status = run_lite.RuntimeStatus()
    status.state = "running"
    status.component_running("poller", True)
    status.dispatcher_tick()

    run_lite.write_runtime_status(status, status_path)

    raw = status_path.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert payload["schema"] == run_lite._RUNTIME_STATUS_SCHEMA
    assert payload["pid"] == os.getpid()
    assert payload["state"] == "running"
    assert payload["components"]["dispatcher"]["ticks"] == 1
    assert payload["components"]["poller"]["running"] is True
    assert canary not in raw
    assert "token" not in raw.lower()
    assert list(status_path.parent.iterdir()) == [status_path]


async def test_heartbeat_loop_pings_watchdog_and_writes_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink: list[tuple[bytes, Any]] = []
    monkeypatch.setattr(run_lite, "socket", _FakeSocketModule(sink))
    watchdog = run_lite.SystemdWatchdog(
        {"NOTIFY_SOCKET": "/run/systemd/notify", "WATCHDOG_USEC": "3000000"}
    )
    status = run_lite.RuntimeStatus()
    status.state = "running"
    stop_event = asyncio.Event()
    status_path = tmp_path / "runtime-status.json"
    task = asyncio.create_task(
        run_lite.heartbeat_loop(
            watchdog, status, stop_event, status_file=status_path, interval=0.05
        )
    )
    await asyncio.sleep(0.12)
    stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)

    assert any(payload == b"WATCHDOG=1" for payload, _address in sink)
    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["state"] == "running"
    assert payload["heartbeat_at"]


async def test_supervise_component_restarts_and_exits_on_stop() -> None:
    stop_event = asyncio.Event()
    status = run_lite.RuntimeStatus()
    calls = 0

    async def flaky_component() -> None:
        nonlocal calls
        calls += 1
        return

    task = asyncio.create_task(
        run_lite.supervise_component(
            "probe", flaky_component, stop_event, status, restart_delay=0.02
        )
    )
    for _ in range(100):
        if calls >= 2:
            break
        await asyncio.sleep(0.01)
    stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)

    assert calls >= 2
    component = status.components["probe"]
    assert component["restarts"] >= 1
    assert component["running"] is False


class _FakeQueue:
    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class _FakeBind:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class _FakeDeps:
    def __init__(self, queue: _FakeQueue, bind: _FakeBind) -> None:
        self.queue = queue
        self.session_factory = SimpleNamespace(kw={"bind": bind})
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


async def test_graceful_shutdown_cancels_components_and_closes_resources(
    tmp_path: Path,
) -> None:
    cancelled = asyncio.Event()

    async def forever() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    component = asyncio.create_task(forever())
    await asyncio.sleep(0)
    queue = _FakeQueue()
    bind = _FakeBind()
    fake_deps = _FakeDeps(queue, bind)
    status = run_lite.RuntimeStatus()
    status.state = "running"
    status_path = tmp_path / "runtime-status.json"
    watchdog = run_lite.SystemdWatchdog({})

    await run_lite.shutdown_runtime(
        deps=cast(Deps, fake_deps),
        component_tasks=[component],
        status=status,
        watchdog=watchdog,
        status_file=status_path,
        shutdown_timeout_seconds=2.0,
    )

    assert cancelled.is_set()
    assert component.cancelled()
    assert queue.closed >= 1
    assert fake_deps.closed == 1
    assert bind.disposed is True
    assert status.state == "stopped"
    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["state"] == "stopped"


async def test_graceful_shutdown_is_bounded_when_queue_close_stalls(tmp_path: Path) -> None:
    class _StuckQueue:
        async def close(self) -> None:
            await asyncio.sleep(3600)

    queue = _StuckQueue()
    bind = _FakeBind()

    class _Deps(_FakeDeps):
        def __init__(self) -> None:
            super().__init__(cast(Any, queue), bind)

    fake_deps = _Deps()
    status = run_lite.RuntimeStatus()
    watchdog = run_lite.SystemdWatchdog({})
    started = time.monotonic()

    await run_lite.shutdown_runtime(
        deps=cast(Deps, fake_deps),
        component_tasks=[],
        status=status,
        watchdog=watchdog,
        status_file=tmp_path / "runtime-status.json",
        shutdown_timeout_seconds=0.2,
    )

    assert time.monotonic() - started < 2.0
    assert status.state == "stopped"
    assert fake_deps.closed == 1


async def test_run_lite_main_recovers_abandoned_work_and_stops_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "sahayak.db"
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        queue_backend="inline",
        owner_telegram_id="",
        _env_file=None,
    )
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    now = _naive_now()
    async with factory() as session:
        session.add_all(
            [
                Event(
                    channel="telegram",
                    channel_message_id="main-recover",
                    payload={"text": "pending"},
                    status="pending",
                    claim_token="dead-token",
                    claimed_at=now,
                ),
                Outbox(
                    channel="telegram",
                    chat_id="1",
                    payload={"text": "recover me"},
                    dedupe_key="main-recover-outbox",
                    status="sending",
                    locked_until=now + timedelta(seconds=300),
                ),
            ]
        )
        await session.commit()
    await engine.dispose()

    status_path = tmp_path / "runtime-status.json"
    lock_path = tmp_path / "sahayak.lock"
    released: list[Path] = []
    stop_events: list[asyncio.Event] = []
    dispatches: list[float] = []
    monkeypatch.setattr(run_lite, "lite_settings", lambda: settings)
    monkeypatch.setattr(run_lite, "_STATUS_FILE", status_path)
    monkeypatch.setattr(run_lite, "verify_constitution", lambda: None)
    monkeypatch.setattr(run_lite, "acquire_single_instance_lock", lambda: lock_path)
    monkeypatch.setattr(
        run_lite,
        "release_single_instance_lock",
        lambda lock: released.append(lock),
    )

    def install_handlers(stop_event: asyncio.Event) -> Any:
        stop_events.append(stop_event)
        return lambda: None

    monkeypatch.setattr(run_lite, "install_stop_handlers", install_handlers)

    async def fake_poller(_deps: Deps) -> None:
        await asyncio.Event().wait()

    async def fake_dispatch(_deps: Deps) -> int:
        dispatches.append(1.0)
        return 0

    monkeypatch.setattr(run_lite, "run_poller", fake_poller)
    monkeypatch.setattr(run_lite, "gateway_dispatch", fake_dispatch)

    main_task = asyncio.create_task(run_lite._main())
    for _ in range(500):
        if stop_events and status_path.is_file() and dispatches:
            break
        await asyncio.sleep(0.01)
    assert stop_events and status_path.is_file()
    assert dispatches
    running_payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert running_payload["state"] == "running"

    stop_events[0].set()
    await asyncio.wait_for(main_task, timeout=10.0)

    stopped_payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert stopped_payload["state"] == "stopped"
    assert released == [lock_path]

    verify_engine = build_engine(settings.database_url)
    verify_factory = async_sessionmaker(verify_engine, expire_on_commit=False)
    async with verify_factory() as session:
        event = await session.scalar(
            select(Event).where(Event.channel_message_id == "main-recover")
        )
        outbox = await session.scalar(
            select(Outbox).where(Outbox.dedupe_key == "main-recover-outbox")
        )
    await verify_engine.dispose()
    assert event is not None and event.claim_token is None and event.status == "pending"
    assert outbox is not None and outbox.status == "pending" and outbox.locked_until is None


async def test_graceful_shutdown_checkpoints_wal_before_dispose(tmp_path: Path) -> None:
    database = tmp_path / "wal-shutdown.db"
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        queue_backend="inline",
        _env_file=None,
    )
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id="1",
                payload={"text": "survive shutdown"},
                dedupe_key="wal-shutdown",
                status="pending",
            )
        )
        await session.commit()

    class _Queue:
        async def close(self) -> None:
            return None

    class _Deps:
        def __init__(self) -> None:
            self.queue = _Queue()
            self.session_factory = SimpleNamespace(kw={"bind": engine})
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    deps = _Deps()
    status = run_lite.RuntimeStatus()
    status.state = "running"
    await run_lite.shutdown_runtime(
        deps=cast(Deps, deps),
        component_tasks=[],
        status=status,
        watchdog=run_lite.SystemdWatchdog({}),
        status_file=tmp_path / "runtime-status.json",
        shutdown_timeout_seconds=5.0,
    )

    assert status.state == "stopped"
    assert deps.closed == 1
    wal = database.with_name(database.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0

    verify_engine = build_engine(settings.database_url)
    verify_factory = async_sessionmaker(verify_engine, expire_on_commit=False)
    async with verify_factory() as session:
        row = await session.scalar(select(Outbox).where(Outbox.dedupe_key == "wal-shutdown"))
    await verify_engine.dispose()
    assert row is not None and row.status == "pending"
