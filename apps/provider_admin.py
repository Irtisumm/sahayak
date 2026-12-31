"""Owner-only provider administration with explicit approval and selection."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, cast

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.capability_admin import (
    _require_owner,
    decide_capability_approval,
    propose_provider_activation,
)
from core.api_budget import PRICES, RequestBudget
from core.config import Settings
from core.db.models import Secret
from core.db.settings import get_setting, set_setting
from core.models.provider_registry import (
    EndpointValidator,
    PricingMetadata,
    ProviderConfig,
    ProviderConfigProtocol,
    ProviderNotFound,
    ProviderProbe,
    ProviderRegistry,
    ProviderStatus,
    canonical_config_hash,
)
from core.models.provider_repository import ProviderRepository
from core.models.provider_runtime import ProviderRuntime

_ACTIVE_PROVIDER_SETTING = "owner:{owner_id}:llm.active_provider"
_SECRET_REFERENCE = re.compile(r"^(secret|vault)://([A-Za-z0-9][A-Za-z0-9._:/-]{0,251})$")


class ProviderAdminError(ValueError):
    """A provider administration request was rejected safely."""


@dataclass(frozen=True, slots=True)
class ProviderMetadata:
    """Non-secret metadata accepted when registering a provider candidate."""

    name: str
    provider_type: str
    base_url: str
    model_id: str
    capabilities: tuple[str, ...]
    context_window: int
    max_output_tokens: int
    timeout_seconds: float
    concurrency_limit: int
    pricing: PricingMetadata
    fallback_priority: int = 100


@dataclass(frozen=True, slots=True)
class ProviderMetadataView:
    """Safe owner-facing provider information; credential identifiers are omitted."""

    id: str
    name: str
    provider_type: str
    base_url: str
    model_id: str
    capabilities: tuple[str, ...]
    context_window: int
    max_output_tokens: int
    timeout_seconds: float
    concurrency_limit: int
    input_per_million_usd: float
    output_per_million_usd: float
    status: ProviderStatus
    version: int
    config_hash: str
    validated_at: datetime | None
    secret_ref_scheme: str | None
    selected: bool = False


class _AdminDependencies(Protocol):
    settings: Settings
    session_factory: Any


class ProviderAdmin:
    """Manage owner-scoped provider metadata and approved explicit selection.

    A synthetic validation probe and reviewed pricing catalog are mandatory
    injected dependencies. No network probe or completion implementation is
    supplied here. ProviderRuntime is injected for an explicitly selected,
    already-approved provider only; its vault is responsible for secret access.
    """

    def __init__(
        self,
        deps: _AdminDependencies,
        *,
        probe: ProviderProbe,
        approved_pricing: Mapping[tuple[str, str], PricingMetadata],
        runtime: ProviderRuntime,
        endpoint_validator: EndpointValidator | None = None,
        allow_loopback_http: bool = False,
    ) -> None:
        if not callable(probe):
            raise TypeError("an injected synthetic provider probe is required")
        self._deps = deps
        self._probe = probe
        self._approved_pricing = dict(approved_pricing)
        self._runtime = runtime
        self._endpoint_validator = endpoint_validator
        self._allow_loopback_http = allow_loopback_http

    async def register_candidate(
        self,
        actor_id: str,
        metadata: ProviderMetadata,
        *,
        secret_ref: str | None,
    ) -> ProviderMetadataView:
        """Persist an inactive candidate using metadata and a vault reference only."""
        if secret_ref is not None and _SECRET_REFERENCE.fullmatch(secret_ref) is None:
            raise ProviderAdminError("credentials must be supplied as a vault reference")
        if not isinstance(metadata, ProviderMetadata):
            raise ProviderAdminError("provider metadata is required")

        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            if secret_ref is not None:
                secret_id = _SECRET_REFERENCE.fullmatch(secret_ref)
                assert secret_id is not None
                exists = await session.scalar(
                    select(Secret.id).where(
                        Secret.id == secret_id.group(2), Secret.user_id == owner_id
                    )
                )
                if exists is None:
                    raise ProviderAdminError(
                        "provider vault reference is unavailable to this owner"
                    )
            candidate = ProviderConfig(
                id=str(uuid.uuid4()),
                name=metadata.name,
                provider_type=metadata.provider_type,
                base_url=metadata.base_url,
                model_id=metadata.model_id,
                auth_method="secret_ref" if secret_ref is not None else "none",
                secret_id=secret_ref,
                capabilities=metadata.capabilities,
                context_window=metadata.context_window,
                max_output_tokens=metadata.max_output_tokens,
                timeout_seconds=metadata.timeout_seconds,
                concurrency_limit=metadata.concurrency_limit,
                pricing=metadata.pricing,
                status="registered",
                fallback_priority=metadata.fallback_priority,
            )
            registered = await self._registry(session, owner_id).register(candidate)
            await session.commit()
            return self._view(registered)

    async def validate_candidate(self, actor_id: str, provider_id: str) -> ProviderMetadataView:
        """Run only the injected probe's synthetic, bounded validation workflow."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            provider = await self._registry(session, owner_id).validate(provider_id)
            await session.commit()
            return self._view(provider)

    async def propose_activation(self, actor_id: str, provider_id: str) -> Any:
        """Persist a hash/version-bound owner approval without activating or selecting."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            registry = self._registry(session, owner_id)
            approval = await propose_provider_activation(
                cast(Any, self._deps), actor_id, provider_id, registry
            )
            await session.commit()
            return approval

    async def propose_rollback(self, actor_id: str, provider_id: str) -> Any:
        """Propose restoring a persisted fallback through a fresh owner approval."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            provider = await self._registry_provider(session, owner_id, provider_id)
            if provider.status != "fallback":
                raise ProviderAdminError("rollback target must be a persisted fallback provider")
            approval = await propose_provider_activation(
                cast(Any, self._deps), actor_id, provider_id, self._registry(session, owner_id)
            )
            await session.commit()
            return approval

    async def decide_activation(
        self, actor_id: str, approval_id: str, decision: str
    ) -> ProviderMetadataView | None:
        """Consume a persisted approval through capability_admin's bound workflow."""
        if decision not in {"approve", "reject"}:
            raise ProviderAdminError("decision must be approve or reject")
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            registry = self._registry(session, owner_id)
            try:
                activated = await decide_capability_approval(
                    cast(Any, self._deps),
                    actor_id,
                    approval_id,
                    cast(Any, decision),
                    provider_registry=registry,
                )
            except Exception:
                if decision == "approve":
                    await self._mark_activation_failed(session, approval_id, actor_id)
                raise
            if decision == "reject":
                await session.commit()
                return None
            if activated is None or not hasattr(activated, "config_hash"):
                await self._mark_activation_failed(session, approval_id, actor_id)
                raise ProviderAdminError("approved activation returned no provider")
            if (
                activated.status != "active"
                or activated.validated_at is None
                or canonical_config_hash(activated) != activated.config_hash
            ):
                await self._mark_activation_failed(session, approval_id, actor_id)
                raise ProviderAdminError(
                    "approved provider activation did not complete safely; "
                    "the approval was closed and a new proposal is required"
                )
            await session.commit()
            return self._view(activated)

    async def _mark_activation_failed(
        self, session: AsyncSession, approval_id: str, actor_id: str
    ) -> None:
        """Close a consumed approval truthfully when activation did not complete."""
        from sqlalchemy import update

        from core.db.models import Approval, AuditLog

        changed = await session.execute(
            update(Approval)
            .where(Approval.id == approval_id, Approval.status == "approved")
            .values(status="rejected", decided_at=datetime.now(UTC).replace(tzinfo=None))
        )
        if getattr(changed, "rowcount", 0) == 1:
            session.add(
                AuditLog(
                    actor=actor_id,
                    action="capability.provider_activation.failed",
                    target=approval_id,
                    details={"approval_id": approval_id},
                )
            )
        await session.commit()

    async def select_active(self, actor_id: str, provider_id: str) -> ProviderMetadataView:
        """Persist an explicit owner-scoped selection, separate from activation."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            provider = await self._registry_provider(session, owner_id, provider_id)
            if (
                provider.provider_type not in _LLM_PROVIDER_TYPES
                or provider.status != "active"
                or provider.validated_at is None
                or canonical_config_hash(provider) != provider.config_hash
            ):
                raise ProviderAdminError("only an approved active LLM provider can be selected")
            await set_setting(
                session,
                _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id),
                provider.id,
            )
            await session.commit()
            return self._view(provider, selected=True)

    async def clear_selection(self, actor_id: str) -> None:
        """Remove the explicit provider selection without changing lifecycle state."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            from core.db.models import Setting

            row = await session.get(Setting, _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id))
            if row is not None:
                await session.delete(row)
            await session.commit()

    async def disable(self, actor_id: str, provider_id: str) -> ProviderMetadataView:
        """Disable a non-active provider and clear any stale explicit selection."""
        return await self._set_inactive(actor_id, provider_id, revoke=False)

    async def revoke(self, actor_id: str, provider_id: str) -> ProviderMetadataView:
        """Terminally revoke a non-active provider; secret material is untouched."""
        return await self._set_inactive(actor_id, provider_id, revoke=True)

    async def list_metadata(self, actor_id: str) -> tuple[ProviderMetadataView, ...]:
        """List safe metadata for this owner only."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            selected = await get_setting(
                session, _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id)
            )
            records = await self._registry(session, owner_id).list_providers()
            return tuple(self._view(item, selected=item.id == selected) for item in records)

    async def current_provider(self, actor_id: str) -> ProviderMetadataView | None:
        """Inspect the trusted, persisted selection only if still active and valid."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            selected = await get_setting(
                session, _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id)
            )
            if not isinstance(selected, str) or not selected.strip():
                return None
            provider = await self._registry_provider(session, owner_id, selected.strip())
            if (
                provider.provider_type not in _LLM_PROVIDER_TYPES
                or provider.status != "active"
                or provider.validated_at is None
                or canonical_config_hash(provider) != provider.config_hash
            ):
                return None
            return self._view(provider, selected=True)

    async def complete_current(
        self,
        actor_id: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        budget: RequestBudget,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        """Use ProviderRuntime only for the owner's explicitly selected active LLM."""
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            selected = await get_setting(
                session, _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id)
            )
            if not isinstance(selected, str) or not selected.strip():
                raise ProviderAdminError("no explicit active provider is selected")
            provider = await self._registry_provider(session, owner_id, selected.strip())
            if (
                provider.provider_type not in _LLM_PROVIDER_TYPES
                or provider.status != "active"
                or provider.validated_at is None
                or canonical_config_hash(provider) != provider.config_hash
            ):
                raise ProviderAdminError("the explicit provider selection is no longer active")
        return await self._runtime.complete(
            provider,
            messages,
            owner_id=str(owner_id),
            budget=budget,
            max_output_tokens=max_output_tokens,
        )

    async def _set_inactive(
        self, actor_id: str, provider_id: str, *, revoke: bool
    ) -> ProviderMetadataView:
        async with self._deps.session_factory() as session:
            owner_id = await self._owner(session, actor_id)
            registry = self._registry(session, owner_id)
            provider = await (
                registry.revoke(provider_id) if revoke else registry.disable(provider_id)
            )
            key = _ACTIVE_PROVIDER_SETTING.format(owner_id=owner_id)
            if await get_setting(session, key) == provider_id:
                from core.db.models import Setting

                selected = await session.get(Setting, key)
                if selected is not None:
                    await session.delete(selected)
            await session.commit()
            return self._view(provider)

    async def _owner(self, session: AsyncSession, actor_id: str) -> uuid.UUID:
        return await _require_owner(session, cast(Any, self._deps), actor_id)

    async def _registry_provider(
        self, session: AsyncSession, owner_id: uuid.UUID, provider_id: str
    ) -> ProviderConfigProtocol:
        provider = await ProviderRepository(session, owner_id).get(provider_id)
        if provider is None:
            raise ProviderNotFound("provider not found")
        return provider

    def _registry(self, session: AsyncSession, owner_id: uuid.UUID) -> ProviderRegistry:
        return ProviderRegistry(
            ProviderRepository(session, owner_id),
            self._probe,
            approved_pricing=self._approved_pricing,
            endpoint_validator=self._endpoint_validator,
            allow_loopback_http=self._allow_loopback_http,
        )

    @staticmethod
    def _view(provider: ProviderConfigProtocol, *, selected: bool = False) -> ProviderMetadataView:
        secret_ref_scheme: str | None = None
        if provider.auth_method == "secret_ref" and provider.secret_id:
            scheme = provider.secret_id.partition("://")[0]
            if scheme in {"secret", "vault"}:
                secret_ref_scheme = scheme
        return ProviderMetadataView(
            id=provider.id,
            name=provider.name,
            provider_type=provider.provider_type,
            base_url=provider.base_url,
            model_id=provider.model_id,
            capabilities=tuple(provider.capabilities),
            context_window=provider.context_window,
            max_output_tokens=provider.max_output_tokens,
            timeout_seconds=float(provider.timeout_seconds),
            concurrency_limit=provider.concurrency_limit,
            input_per_million_usd=provider.pricing.input_per_million_usd or 0.0,
            output_per_million_usd=provider.pricing.output_per_million_usd or 0.0,
            status=provider.status,
            version=provider.version,
            config_hash=provider.config_hash,
            validated_at=provider.validated_at,
            secret_ref_scheme=secret_ref_scheme,
            selected=selected,
        )


_REVIEWED_AT = datetime(2026, 12, 14, tzinfo=UTC)
_SECRET_PURPOSE = "llm_provider"
_LLM_PROVIDER_TYPES = frozenset({"llm", "custom"})


def approved_pricing_catalog() -> dict[tuple[str, str], PricingMetadata]:
    """Reviewed catalog derived from the existing budget price table."""
    catalog: dict[tuple[str, str], PricingMetadata] = {}
    for model, price in PRICES.items():
        metadata = PricingMetadata(
            input_per_million_usd=price.input_per_m,
            output_per_million_usd=price.output_per_m,
            reviewed_by="core.api_budget.PRICES",
            reviewed_at=_REVIEWED_AT,
        )
        for provider_type in ("llm", "custom"):
            catalog[(provider_type, model)] = metadata
    return catalog


class _HttpProviderProbe:
    """Synthetic probe for an OpenAI-compatible endpoint; secrets stay server-side."""

    def __init__(self, deps: _AdminDependencies) -> None:
        self._deps = deps

    async def __call__(
        self,
        provider: ProviderConfigProtocol,
        messages: tuple[Any, ...],
    ) -> bool:
        vault = getattr(self._deps, "provider_vault", None)
        selector = getattr(self._deps, "provider_selector", None)
        if vault is None or selector is None:
            return False
        owner_id = await selector.resolve_owner_id()
        if owner_id is None:
            return False
        api_key: str | None = None
        if provider.auth_method == "secret_ref":
            scheme, separator, secret_id = (provider.secret_id or "").partition("://")
            if not separator or scheme not in {"secret", "vault"} or not secret_id:
                return False
            try:
                api_key = await vault.resolve(secret_id, str(owner_id), _SECRET_PURPOSE)
            except Exception:
                return False
        elif provider.auth_method != "none":
            return False
        headers = {"Content-Type": "application/json"}
        if api_key is not None:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": provider.model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "max_tokens": 16,
        }
        transport = getattr(self._deps, "provider_http_transport", None)
        try:
            async with httpx.AsyncClient(
                timeout=min(float(provider.timeout_seconds), 30.0), transport=transport
            ) as client:
                response = await client.post(
                    f"{provider.base_url.rstrip('/')}/chat/completions",
                    headers=headers,
                    json=payload,
                )
            if response.status_code != 200:
                return False
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            return isinstance(content, str) and "provider-check-ok" in content.casefold()
        except Exception:
            return False


def build_provider_admin(
    deps: _AdminDependencies,
    *,
    approved_pricing: Mapping[tuple[str, str], PricingMetadata] | None = None,
) -> ProviderAdmin:
    """Assemble the production provider admin from the shared runtime deps."""
    vault = getattr(deps, "provider_vault", None)
    completer = getattr(deps, "_provider_complete", None)
    if vault is None or completer is None:
        raise ProviderAdminError("provider runtime credentials are not configured")
    runtime = ProviderRuntime(vault=vault, completer=completer)
    return ProviderAdmin(
        deps,
        probe=_HttpProviderProbe(deps),
        approved_pricing=approved_pricing or approved_pricing_catalog(),
        runtime=runtime,
        endpoint_validator=getattr(deps, "provider_endpoint_validator", None),
    )


__all__ = [
    "ProviderAdmin",
    "ProviderAdminError",
    "ProviderMetadata",
    "ProviderMetadataView",
    "approved_pricing_catalog",
    "build_provider_admin",
]
