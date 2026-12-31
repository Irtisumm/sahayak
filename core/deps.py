"""Runtime dependency container assembled per process (API / worker / lite)."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.api_budget import PRICES, RequestBudget
from core.channels.base import ChannelAdapter
from core.channels.telegram import TelegramAdapter
from core.config import Settings, get_settings
from core.db.session import build_session_factory
from core.db.settings import get_setting
from core.models.llm_router import LLMClient, OwnerResolver
from core.models.provider_registry import canonical_config_hash
from core.models.provider_repository import ProviderRepository
from core.queue import JobQueue, build_queue
from core.security.auth import AuthService
from core.security.crypto import SecretVault

if TYPE_CHECKING:
    from core.gateway.gateway import Gateway
    from core.models.provider_registry import ProviderConfigProtocol

log = structlog.get_logger("core.deps")


class _OwnerResolver:
    """Resolve only the configured allowlisted owner identity."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], telegram_id: str) -> None:
        self._session_factory = session_factory
        self._telegram_id = telegram_id

    async def resolve_owner_id(self) -> uuid.UUID | None:
        if not self._telegram_id.strip():
            return None
        from core.db.models import ChannelIdentity, User

        async with self._session_factory() as session:
            result = await session.execute(
                select(ChannelIdentity.user_id)
                .join(User, User.id == ChannelIdentity.user_id)
                .where(
                    ChannelIdentity.channel == "telegram",
                    ChannelIdentity.channel_user_id == self._telegram_id,
                    ChannelIdentity.allowed.is_(True),
                    User.role == "owner",
                )
            )
            owner_ids = result.scalars().all()
        return owner_ids[0] if len(owner_ids) == 1 else None


class _ProviderSelector:
    """Owner-scoped selector which returns only the explicitly requested LLM."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        owner_resolver: OwnerResolver,
    ) -> None:
        self._session_factory = session_factory
        self._owner_resolver = owner_resolver

    async def resolve_owner_id(self) -> uuid.UUID | None:
        """Resolve the configured owner for probe-time credential access."""
        return await self._owner_resolver.resolve_owner_id()

    async def load_active_selection(self) -> str | None:
        """Read the explicit active-provider request from persisted settings."""
        owner_id = await self._owner_resolver.resolve_owner_id()
        if owner_id is None:
            return None
        async with self._session_factory() as session:
            selected = await get_setting(session, f"owner:{owner_id}:llm.active_provider")
        if not isinstance(selected, str) or not selected.strip():
            return None
        return selected.strip()

    async def select_active(self, provider_id: str) -> ProviderConfigProtocol | None:
        owner_id = await self._owner_resolver.resolve_owner_id()
        if owner_id is None:
            return None
        async with self._session_factory() as session:
            records = await ProviderRepository(session, owner_id).list()
        for provider in records:
            if (
                provider.id == provider_id
                and provider.provider_type in {"llm", "custom"}
                and provider.status == "active"
                and provider.validated_at is not None
                and canonical_config_hash(provider) == provider.config_hash
            ):
                return provider
        return None

    async def select_snapshot(
        self,
        *,
        provider_id: str,
        version: int,
        config_hash: str,
    ) -> ProviderConfigProtocol | None:
        """Restore one authorized historical provider configuration.

        The snapshot is reconstructed from the append-only safe history and the
        provider's credential reference. A revoked provider, a mismatched
        fingerprint, or an unverifiable configuration fails closed.
        """
        owner_id = await self._owner_resolver.resolve_owner_id()
        if owner_id is None:
            return None
        try:
            async with self._session_factory() as session:
                snapshot = await ProviderRepository(session, owner_id).get_snapshot(
                    provider_id, version, config_hash
                )
        except Exception:
            return None
        if snapshot is None:
            return None
        if snapshot.provider_type not in {"llm", "custom"}:
            return None
        if canonical_config_hash(snapshot) != snapshot.config_hash:
            return None
        return snapshot


class _SessionSecretVault:
    """Open a short-lived session for each owner-scoped secret resolution."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], key: str) -> None:
        self._session_factory = session_factory
        self._key = key

    async def resolve(self, secret_id: str, owner_id: str, purpose: str) -> str:
        async with self._session_factory() as session:
            return await SecretVault(session, self._key).resolve(secret_id, owner_id, purpose)

    def __repr__(self) -> str:
        return "_SessionSecretVault()"


async def _http_provider_completer(
    provider: ProviderConfigProtocol,
    messages: list[dict[str, Any]],
    max_tokens: int,
    api_key: str | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """OpenAI-compatible adapter invoked only by explicit provider selection."""
    headers = {"Content-Type": "application/json"}
    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(
            timeout=provider.timeout_seconds, transport=transport
        ) as client:
            response = await client.post(
                f"{provider.base_url.rstrip('/')}/chat/completions",
                headers=headers,
                json={"model": provider.model_id, "messages": messages, "max_tokens": max_tokens},
            )
        response.raise_for_status()
        payload = response.json()
        choice = payload["choices"][0]
        message = choice["message"]
        usage = payload.get("usage")
        return {
            "text": str(message.get("content") or ""),
            "usage": usage if isinstance(usage, dict) else None,
        }
    except Exception:
        # Never include the request, URL, response body, or auth header in errors.
        raise RuntimeError("provider HTTP completion failed") from None


class Deps:
    @staticmethod
    def _request_budget(settings: Settings) -> RequestBudget:
        """Create one shared authorization ledger for any explicit LLM route."""
        rolling_window_seconds = settings.llm_budget_rolling_window_seconds
        if rolling_window_seconds > 0:
            deadline_seconds = 0.0
            rolling_window: float | None = rolling_window_seconds
        else:
            deadline_seconds = settings.llm_budget_minutes * 60.0
            rolling_window = None
        return RequestBudget(
            max_requests=settings.llm_budget_max_requests,
            max_input_tokens=settings.llm_budget_max_input_tokens,
            max_output_tokens=settings.llm_budget_max_output_tokens,
            max_cost_usd=settings.llm_budget_max_cost_usd,
            deadline_seconds=deadline_seconds,
            prices=dict(PRICES),
            state_path=Path(settings.llm_budget_state_path)
            if settings.llm_budget_state_path
            else None,
            rolling_window_seconds=rolling_window,
        )

    @staticmethod
    def _cloud_budget(settings: Settings) -> RequestBudget | None:
        """Return a budget only when the legacy cloud route is authorized."""
        if not (settings.llm_allow_cloud and settings.llm_model_cloud):
            return None
        return Deps._request_budget(settings)

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.started_at = time.monotonic()
        self.session_factory = build_session_factory(settings.database_url)
        self.adapters: dict[str, ChannelAdapter] = {
            "telegram": TelegramAdapter(
                settings.telegram_bot_token,
                settings.telegram_api_base,
                webhook_secret=settings.telegram_webhook_secret,
            ),
        }
        self.queue: JobQueue = build_queue(settings)
        self.auth = AuthService()
        # The budget is shared across legacy cloud and explicit registry routes;
        # no registry route is selected unless a caller passes an explicit ID.
        self.provider_budget = self._request_budget(settings)
        # Tests may inject a mock transport; production uses the real network.
        self.provider_http_transport: httpx.AsyncBaseTransport | None = None
        self.provider_endpoint_validator: Any | None = None
        owner_resolver = _OwnerResolver(self.session_factory, settings.owner_telegram_id)
        self.provider_vault = (
            _SessionSecretVault(self.session_factory, settings.master_encryption_key)
            if settings.master_encryption_key
            else None
        )
        self.provider_selector = _ProviderSelector(self.session_factory, owner_resolver)
        self.llm = LLMClient(
            settings,
            budget=self.provider_budget,
            provider_vault=self.provider_vault,
            provider_completer=self._provider_complete,
            provider_selector=self.provider_selector,
            owner_resolver=owner_resolver,
        )
        from core.gateway.gateway import Gateway

        self.gateway: Gateway = Gateway(self)

    async def _provider_complete(
        self,
        provider: ProviderConfigProtocol,
        messages: list[dict[str, Any]],
        max_tokens: int,
        api_key: str | None,
    ) -> dict[str, Any]:
        return await _http_provider_completer(
            provider,
            messages,
            max_tokens,
            api_key,
            transport=self.provider_http_transport,
        )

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
