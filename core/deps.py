"""Runtime dependency container assembled per process (API / worker / lite)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from core.channels.base import ChannelAdapter
from core.channels.telegram import TelegramAdapter
from core.config import Settings, get_settings
from core.db.session import build_session_factory
from core.models.llm_router import LLMClient
from core.queue import JobQueue, build_queue
from core.security.auth import AuthService

if TYPE_CHECKING:
    from core.gateway.gateway import Gateway


class Deps:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.started_at = time.monotonic()
        self.session_factory = build_session_factory(settings.database_url)
        self.llm = LLMClient(settings)
        self.adapters: dict[str, ChannelAdapter] = {
            "telegram": TelegramAdapter(
                settings.telegram_bot_token,
                settings.telegram_api_base,
                webhook_secret=settings.telegram_webhook_secret,
            ),
        }
        self.queue: JobQueue = build_queue(settings)
        self.auth = AuthService()
        from core.gateway.gateway import Gateway

        self.gateway: Gateway = Gateway(self)

    @property
    def telegram(self) -> TelegramAdapter:
        adapter = self.adapters["telegram"]
        if not isinstance(adapter, TelegramAdapter):
            raise RuntimeError("telegram adapter not available")
        return adapter

    async def close(self) -> None:
        await self.queue.close()
        for adapter in self.adapters.values():
            close = getattr(adapter, "aclose", None)
            if close is not None:
                await close()


_deps: Deps | None = None


def get_default_deps() -> Deps:
    global _deps
    if _deps is None:
        _deps = Deps(get_settings())
    return _deps


def reset_default_deps() -> None:
    """Clear the cached deps (used by tests to inject fresh settings)."""
    global _deps
    _deps = None
