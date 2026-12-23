"""Durable owner approvals for provider and integration activation."""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import (
    Approval,
    AuditLog,
    ChannelIdentity,
    IntegrationConfig,
    Secret,
    User,
)
from core.db.models import ProviderConfig as ProviderConfigRow

if TYPE_CHECKING:
    from core.deps import Deps

APPROVAL_TTL = timedelta(minutes=30)
_PROVIDER_ACTION = "capability.provider_activation"
_INTEGRATION_ACTION = "capability.integration_activation"
_SECRET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")
Decision = Literal["approve", "reject"]


class ProviderActivationRegistry(Protocol):
    async def propose_activation(self, provider_id: str) -> Any: ...

    async def activate(self, proposal: Any, approved_hash: str) -> Any: ...


class IntegrationApprovalRegistry(Protocol):
    async def propose_approval(self, integration_id: str, *, owner_id: str) -> Any: ...

    async def approve(self, proposal: Any, *, owner_id: str, approval_token: str) -> Any: ...


class CapabilityApprovalError(ValueError):
    """An approval is invalid, expired, replayed, or no longer current."""


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _target_digest(target: str | None) -> str:
    return hashlib.sha256((target or "").encode("utf-8")).hexdigest()


async def _require_owner(session: AsyncSession, deps: Deps, actor_id: str) -> uuid.UUID:
    """Resolve only the configured, allowlisted owner channel identity."""
    configured_owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not actor_id or not configured_owner or not hmac.compare_digest(actor_id, configured_owner):
        raise PermissionError("capability administration is owner-only")
    identity = await session.scalar(
        select(ChannelIdentity).where(
            ChannelIdentity.channel == "telegram",
            ChannelIdentity.channel_user_id == actor_id,
            ChannelIdentity.allowed.is_(True),
        )
    )
    if identity is None:
        raise PermissionError("capability administration is owner-only")
    user = await session.get(User, identity.user_id)
    if user is None or user.role != "owner":
        raise PermissionError("capability administration is owner-only")
    return uuid.UUID(str(user.id))


async def _require_secret_reference(
    session: AsyncSession, owner_id: uuid.UUID, secret_id: str | None, auth_method: str
) -> None:
    """Ensure persisted credentials are owner-owned vault references, never plaintext."""
    if auth_method == "none":
        if secret_id is not None:
            raise CapabilityApprovalError(
                "unauthenticated configuration contains a secret reference"
            )
        return
    if auth_method != "secret_ref" or not secret_id or not _SECRET_ID_RE.fullmatch(secret_id):
        raise CapabilityApprovalError("credentials must use an existing vault secret reference")
    exists = await session.scalar(
        select(Secret.id).where(Secret.id == secret_id, Secret.user_id == owner_id)
    )
    if exists is None:
        raise CapabilityApprovalError("credentials must use an existing vault secret reference")


async def propose_provider_activation(
    deps: Deps,
    actor_id: str,
    provider_id: str,
    registry: ProviderActivationRegistry,
    *,
    ttl: timedelta = APPROVAL_TTL,
) -> Approval:
    """Persist a one-time approval bound to a registered provider's current config."""
    try:
        config_uuid = uuid.UUID(provider_id)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("provider id must be a UUID") from None
    if not 0 < ttl.total_seconds() <= APPROVAL_TTL.total_seconds():
        raise ValueError("approval lifetime must be positive and at most 30 minutes")

    async with deps.session_factory() as session:
        owner_id = await _require_owner(session, deps, actor_id)
        row = await session.scalar(
            select(ProviderConfigRow).where(
                ProviderConfigRow.id == config_uuid,
                ProviderConfigRow.owner_id == owner_id,
            )
        )
        if row is None:
            raise CapabilityApprovalError("provider configuration was not found")
        await _require_secret_reference(session, owner_id, row.secret_id, row.auth_method)
        registry_proposal = await registry.propose_activation(str(config_uuid))
        if (
            registry_proposal.provider_id != str(config_uuid)
            or registry_proposal.config_hash != row.config_hash
            or registry_proposal.version != row.config_version
            or row.lifecycle_state not in {"validated", "fallback"}
        ):
            raise CapabilityApprovalError(
                "provider configuration does not match the current record"
            )

        approval_id = f"apr_{uuid.uuid4().hex}"
        now = _utcnow()
        payload = {
            "action": _PROVIDER_ACTION,
            "owner_id": str(owner_id),
            "target_id": str(config_uuid),
            "config_hash": registry_proposal.config_hash,
            "version": registry_proposal.version,
            "target_digest": _target_digest(row.base_url),
        }
        summary = "Provider activation approval requested. Configuration details are redacted."
        approval = Approval(
            id=approval_id,
            kind="action",
            summary=summary,
            payload=payload,
            status="pending",
            expires_at=now + ttl,
        )
        session.add(approval)
        session.add(
            AuditLog(
                actor=str(owner_id),
                action="capability.provider_activation.proposed",
                target=str(config_uuid),
                details={"approval_id": approval_id, "config_hash": registry_proposal.config_hash},
            )
        )
        await session.commit()
        return approval


async def propose_integration_activation(
    deps: Deps,
    actor_id: str,
    integration_id: str,
    registry: IntegrationApprovalRegistry,
    *,
    ttl: timedelta = APPROVAL_TTL,
) -> Approval:
    """Persist an approval bound to an integration id, version, hash, and target."""
    if not isinstance(integration_id, str) or not integration_id.strip():
        raise ValueError("integration id is required")
    if not 0 < ttl.total_seconds() <= APPROVAL_TTL.total_seconds():
        raise ValueError("approval lifetime must be positive and at most 30 minutes")

    async with deps.session_factory() as session:
        owner_id = await _require_owner(session, deps, actor_id)
        row = await session.scalar(
            select(IntegrationConfig).where(
                IntegrationConfig.id == _parse_integration_uuid(integration_id),
                IntegrationConfig.owner_id == owner_id,
            )
        )
        if row is None:
            raise CapabilityApprovalError("integration configuration was not found")
        await _require_secret_reference(session, owner_id, row.secret_id, row.auth_method)
        if row.lifecycle_state != "inactive":
            raise CapabilityApprovalError("only inactive integrations can be proposed")
        registry_proposal = await registry.propose_approval(integration_id, owner_id=str(owner_id))
        if (
            registry_proposal.integration_id != integration_id
            or registry_proposal.config_hash != row.config_hash
            or registry_proposal.version != row.config_version
        ):
            raise CapabilityApprovalError(
                "integration configuration does not match the current record"
            )

        approval_id = f"apr_{uuid.uuid4().hex}"
        now = _utcnow()
        payload = {
            "action": _INTEGRATION_ACTION,
            "owner_id": str(owner_id),
            "target_id": integration_id,
            "config_hash": registry_proposal.config_hash,
            "version": registry_proposal.version,
            "target_digest": _target_digest(row.base_url),
        }
        summary = "Integration activation approval requested. Configuration details are redacted."
        approval = Approval(
            id=approval_id,
            kind="action",
            summary=summary,
            payload=payload,
            status="pending",
            expires_at=now + ttl,
        )
        session.add(approval)
        session.add(
            AuditLog(
                actor=str(owner_id),
                action="capability.integration_activation.proposed",
                target=integration_id,
                details={"approval_id": approval_id, "config_hash": registry_proposal.config_hash},
            )
        )
        await session.commit()
        return approval


def _parse_integration_uuid(integration_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(integration_id)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("integration id must be a UUID") from None


async def decide_capability_approval(
    deps: Deps,
    actor_id: str,
    approval_id: str,
    decision: Decision,
    *,
    provider_registry: ProviderActivationRegistry | None = None,
    integration_registry: IntegrationApprovalRegistry | None = None,
) -> Any | None:
    """Atomically consume a live approval, then activate the exact approved record."""
    if decision not in {"approve", "reject"}:
        raise ValueError("decision must be approve or reject")
    now = _utcnow()
    async with deps.session_factory() as session:
        owner_id = await _require_owner(session, deps, actor_id)
        row = await session.get(Approval, approval_id)
        payload = row.payload if row is not None and isinstance(row.payload, dict) else {}
        action = payload.get("action")
        if (
            row is None
            or row.kind != "action"
            or row.status != "pending"
            or payload.get("owner_id") != str(owner_id)
            or action not in {_PROVIDER_ACTION, _INTEGRATION_ACTION}
        ):
            raise CapabilityApprovalError("approval is unavailable or already consumed")
        if row.expires_at is not None and row.expires_at <= now:
            changed = await session.execute(
                update(Approval)
                .where(Approval.id == approval_id, Approval.status == "pending")
                .values(status="expired", decided_at=now)
            )
            if getattr(changed, "rowcount", 0) != 1:
                await session.rollback()
                raise CapabilityApprovalError("approval is unavailable or already consumed")
            session.add(
                AuditLog(
                    actor=str(owner_id),
                    action="capability.approval.expired",
                    target=str(payload.get("target_id", "")),
                    details={"approval_id": approval_id, "config_hash": payload.get("config_hash")},
                )
            )
            await session.commit()
            raise CapabilityApprovalError("approval has expired")

        target_id = payload.get("target_id")
        config_hash = payload.get("config_hash")
        version = payload.get("version")
        target_digest = payload.get("target_digest")
        current_hash: str | None = None
        if action == _PROVIDER_ACTION:
            if provider_registry is None or not isinstance(target_id, str):
                raise CapabilityApprovalError("provider registry is unavailable")
            try:
                target_uuid = uuid.UUID(target_id)
            except ValueError:
                raise CapabilityApprovalError("approval target is invalid") from None
            config_row = await session.scalar(
                select(ProviderConfigRow).where(
                    ProviderConfigRow.id == target_uuid,
                    ProviderConfigRow.owner_id == owner_id,
                )
            )
            if config_row is not None:
                await _require_secret_reference(
                    session, owner_id, config_row.secret_id, config_row.auth_method
                )
                current_hash = config_row.config_hash
                current_version = config_row.config_version
                current_target = _target_digest(config_row.base_url)
            else:
                current_version = None
                current_target = ""
        else:
            if integration_registry is None or not isinstance(target_id, str):
                raise CapabilityApprovalError("integration registry is unavailable")
            integration_row = await session.scalar(
                select(IntegrationConfig).where(
                    IntegrationConfig.id == _parse_integration_uuid(target_id),
                    IntegrationConfig.owner_id == owner_id,
                )
            )
            if integration_row is not None:
                await _require_secret_reference(
                    session, owner_id, integration_row.secret_id, integration_row.auth_method
                )
                current_hash = integration_row.config_hash
                current_version = integration_row.config_version
                current_target = _target_digest(integration_row.base_url)
            else:
                current_version = None
                current_target = ""

        stale = (
            not isinstance(config_hash, str)
            or not isinstance(version, int)
            or current_hash is None
            or not hmac.compare_digest(current_hash, config_hash)
            or current_version != version
            or not isinstance(target_digest, str)
            or not hmac.compare_digest(current_target, target_digest)
        )
        activation_proposal: Any | None = None
        if not stale and decision == "approve":
            try:
                if action == _PROVIDER_ACTION:
                    provider_registry = cast(ProviderActivationRegistry, provider_registry)
                    activation_proposal = await provider_registry.propose_activation(target_id)
                    stale = (
                        activation_proposal.config_hash != config_hash
                        or activation_proposal.version != version
                    )
                else:
                    integration_registry = cast(IntegrationApprovalRegistry, integration_registry)
                    activation_proposal = await integration_registry.propose_approval(
                        target_id, owner_id=str(owner_id)
                    )
                    stale = (
                        activation_proposal.config_hash != config_hash
                        or activation_proposal.version != version
                    )
            except Exception:
                stale = True

        final_decision = "rejected" if decision == "reject" or stale else "approved"
        changed = await session.execute(
            update(Approval)
            .where(Approval.id == approval_id, Approval.status == "pending")
            .values(status=final_decision, decided_at=now)
        )
        if getattr(changed, "rowcount", 0) != 1:
            await session.rollback()
            raise CapabilityApprovalError("approval is unavailable or already consumed")
        audit_action = (
            "capability.approval.stale" if stale else f"capability.approval.{final_decision}"
        )
        session.add(
            AuditLog(
                actor=str(owner_id),
                action=audit_action,
                target=str(target_id or ""),
                details={"approval_id": approval_id, "config_hash": config_hash},
            )
        )
        await session.commit()

    if stale:
        raise CapabilityApprovalError("configuration changed after approval was requested")
    if decision == "reject":
        return None
    if activation_proposal is None:
        raise CapabilityApprovalError("approval could not be bound to the current configuration")
    if action == _PROVIDER_ACTION:
        provider_registry = cast(ProviderActivationRegistry, provider_registry)
        return await provider_registry.activate(activation_proposal, str(config_hash))
    integration_registry = cast(IntegrationApprovalRegistry, integration_registry)
    return await integration_registry.approve(
        activation_proposal,
        owner_id=str(owner_id),
        approval_token=approval_id,
    )


async def verify_integration_approval(
    deps: Deps,
    *,
    owner_id: str,
    integration_id: str,
    config_hash: str,
    approval_token: str,
) -> bool:
    """ApprovalVerifier callback for IntegrationRegistry, with durable replay checks."""
    async with deps.session_factory() as session:
        row = await session.get(Approval, approval_token)
        payload = row.payload if row is not None and isinstance(row.payload, dict) else {}
        valid = bool(
            row is not None
            and row.status == "approved"
            and (row.expires_at is None or row.expires_at > _utcnow())
            and payload.get("action") == _INTEGRATION_ACTION
            and payload.get("owner_id") == owner_id
            and payload.get("target_id") == integration_id
            and isinstance(payload.get("config_hash"), str)
            and hmac.compare_digest(str(payload.get("config_hash")), config_hash)
            and payload.get("activation_consumed") is not True
        )
        if not valid or row is None:
            return False
        consumed_payload = {**payload, "activation_consumed": True}
        result = await session.execute(
            update(Approval)
            .where(
                Approval.id == approval_token,
                Approval.status == "approved",
                Approval.payload == payload,
            )
            .values(payload=consumed_payload)
        )
        if getattr(result, "rowcount", 0) != 1:
            await session.rollback()
            return False
        session.add(
            AuditLog(
                actor=owner_id,
                action="capability.integration_activation.consumed",
                target=integration_id,
                details={"approval_id": approval_token, "config_hash": config_hash},
            )
        )
        await session.commit()
        return True


__all__ = [
    "APPROVAL_TTL",
    "CapabilityApprovalError",
    "decide_capability_approval",
    "propose_integration_activation",
    "propose_provider_activation",
    "verify_integration_approval",
]
