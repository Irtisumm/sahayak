"""Shared test fixtures: in-memory SQLite + a mocked Telegram transport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from core.channels.telegram import TelegramAdapter
from core.config import Settings
from core.db.base import Base
from core.db.session import build_session_factory, create_all
from core.deps import Deps
from core.queue import InlineQueue

URL = "sqlite+aiosqlite:///:memory:"
TOKEN = "test-token-0000"
OWNER_ID = "12345"
SECRET = "test-secret"


class SpyingQueue:
    """Queue stub that records enqueued jobs."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[str, dict[str, Any]]] = []

    async def enqueue(self, job_name: str, **kwargs: Any) -> str:
        self.enqueued.append((job_name, kwargs))
        return f"spy:{len(self.enqueued)}"

    async def close(self) -> None:
        pass


class TelegramMock:
    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.sent: list[dict[str, Any]] = []
        self.sent_documents: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self._next_message_id = 1000
        self._overrides: dict[str, httpx.Response] = {}
        self.transport = httpx.MockTransport(self._handle)

    @property
    def adapter(self) -> TelegramAdapter:
        return TelegramAdapter(
            self.token,
            "https://api.telegram.org",
            transport=self.transport,
            webhook_secret=SECRET,
        )

    def override(self, method: str, response: httpx.Response) -> None:
        self._overrides[method] = response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rstrip("/").split("/")[-1]
        if method in self._overrides:
            return self._overrides[method]
        data = json.loads(request.content) if request.content and method != "sendDocument" else {}
        if method == "getMe":
            return _ok(
                {"id": 1, "is_bot": True, "first_name": "Sahayak", "username": "sahayak_bot"}
            )
        if method == "sendMessage":
            self.sent.append(data)
            self._next_message_id += 1
            return _ok({"message_id": self._next_message_id})
        if method == "sendDocument":
            self.sent_documents.append(
                {
                    "content_type": request.headers.get("content-type", ""),
                    "body": request.content,
                }
            )
            self._next_message_id += 1
            return _ok({"message_id": self._next_message_id})
        if method == "getUpdates":
            return _ok(list(self.updates))
        if method == "editMessageText":
            self._next_message_id += 1
            return _ok({"message_id": self._next_message_id})
        return _ok(True)


def _ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


@pytest_asyncio.fixture(autouse=True)
async def _shared_db() -> Any:
    # StaticPool keeps one SQLite connection for the in-memory database. It must
    # not cross function-scoped event loops: concurrent InlineQueue work would
    # otherwise acquire an aiosqlite mutex bound to a previous test's loop.
    factory = build_session_factory(URL)
    await create_all(factory)
    yield factory
    await factory.kw["bind"].dispose()


@pytest_asyncio.fixture(autouse=True)
async def _clean(_shared_db: Any) -> Any:
    async with _shared_db() as session:
        for table in reversed(Base.metadata.sorted_tables):
            await session.execute(text(f'DELETE FROM "{table.name}"'))
        await session.commit()
    yield


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url=URL,
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token=TOKEN,
        telegram_api_base="https://api.telegram.org",
        telegram_webhook_secret=SECRET,
        owner_telegram_id=OWNER_ID,
        owner_name="টেস্ট",
        _env_file=None,
    )


@pytest.fixture
def mock() -> TelegramMock:
    return TelegramMock()


@pytest_asyncio.fixture
async def fake_deps(settings: Settings, mock: TelegramMock) -> Any:
    deps = Deps(settings)
    deps.adapters["telegram"] = mock.adapter
    deps.queue = InlineQueue()
    yield deps
    # InlineQueue jobs hold SQLite connections. Drain/cancel them before the
    # next function-scoped event loop reuses the session-scoped in-memory DB.
    await deps.queue.close()


async def bootstrap_owner(deps: Deps) -> None:
    async with deps.session_factory() as session:
        await deps.auth.ensure_owner(session, telegram_id=deps.settings.owner_telegram_id)
        await session.commit()
