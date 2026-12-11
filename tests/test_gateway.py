"""Gateway / webhook / auth tests."""

from __future__ import annotations

import httpx
from sqlalchemy import func, select

from apps.api.main import create_app
from core.db.models import AuditLog, ChannelIdentity, Event, User
from tests.conftest import SECRET, SpyingQueue, bootstrap_owner


def _owner_message(text: str) -> dict:
    return {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": 1700000000,
            "text": text,
        },
    }


async def test_webhook_bad_secret_returns_401(settings, mock) -> None:
    from core.deps import Deps

    deps = Deps(settings)
    deps.adapters["telegram"] = mock.adapter
    app = create_app(deps=deps)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/webhooks/telegram",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_SECRET"

    async with deps.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 0


async def test_webhook_good_secret_journals_and_enqueues(settings, mock) -> None:
    from core.deps import Deps

    deps = Deps(settings)
    deps.adapters["telegram"] = mock.adapter
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)

    app = create_app(deps=deps)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/webhooks/telegram",
            json=_owner_message("হ্যালো"),
            headers={"X-Telegram-Bot-Api-Secret-Token": SECRET},
        )

    assert response.status_code == 200
    assert any(name == "process_event" for name, _ in spy.enqueued)
    async with deps.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Event)) == 1


async def test_unknown_sender_audited_once_no_reply(fake_deps) -> None:
    deps = fake_deps
    payload = {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "from": {"id": 999999, "first_name": "Stranger"},
            "chat": {"id": 999999, "type": "private"},
            "date": 1,
            "text": "hi",
        },
    }
    await deps.gateway.ingest("telegram", payload)
    await deps.gateway.ingest("telegram", payload)  # within the rate-limit window

    async with deps.session_factory() as session:
        audits = await session.scalar(select(func.count()).select_from(AuditLog))
        events = await session.scalar(select(func.count()).select_from(Event))

    assert events == 0
    assert audits == 1  # rate-limited to 1/min


async def test_duplicate_update_produces_one_event(fake_deps) -> None:
    deps = fake_deps
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)

    await deps.gateway.ingest("telegram", _owner_message("হ্যালো"))
    await deps.gateway.ingest("telegram", _owner_message("হ্যালো"))

    async with deps.session_factory() as session:
        events = await session.scalar(select(func.count()).select_from(Event))
    assert events == 1
    assert sum(1 for name, _ in spy.enqueued if name == "process_event") == 1


async def test_owner_bootstrap_idempotent(fake_deps) -> None:
    deps = fake_deps
    await bootstrap_owner(deps)
    await bootstrap_owner(deps)

    async with deps.session_factory() as session:
        users = await session.scalar(select(func.count()).select_from(User))
        identities = await session.scalar(select(func.count()).select_from(ChannelIdentity))

    assert users == 1
    assert identities == 1
