"""Runtime dependency container assembled per process (API / worker / lite)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from core.api_budget import PRICES, RequestBudget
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
    @staticmethod
    def _cloud_budget(settings: Settings) -> RequestBudget | None:
        """A budget exists only for an authorized cloud client.

        Local/fake modes get None (no external transmission is possible), and an
        authorized cloud client gets an enforced, non-resettable budget from
        settings. Cloud WITHOUT a budget is impossible: LLMClient fails closed.
        """
        if not (settings.llm_allow_cloud and settings.llm_model_cloud):
            return None
        rolling_window_seconds = settings.llm_budget_rolling_window_seconds
        if rolling_window_seconds > 0:
            # Permanent rolling window: RequestBudget sets expires_epoch=None,
            # so no fixed deadline conflicts with the rolling window.
            deadline_seconds = 0.0
            rolling_window: float | None = rolling_window_seconds
        else:
            # Legacy fixed-deadline authorization (default).
            deadline_seconds = settings.llm_budget_minutes * 60.0
            rolling_window = None
        return RequestBudget(
            max_requests=settings.llm_budget_max_requests,
            max_input_tokens=settings.llm_budget_max_input_tokens,
            max_output_tokens=settings.llm_budget_max_output_tokens,
            max_cost_usd=settings.llm_budget_max_cost_usd,
            deadline_seconds=deadline_seconds,
            prices=dict(PRICES),
            # QA fix: persist consumption so an app restart cannot renew the
            # authorization (previously state_path was unset here).
            state_path=Path(settings.llm_budget_state_path)
            if settings.llm_budget_state_path
            else None,
            rolling_window_seconds=rolling_window,
        )

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.started_at = time.monotonic()
        self.session_factory = build_session_factory(settings.database_url)
        self.llm = LLMClient(settings, budget=self._cloud_budget(settings))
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
