"""Durable, owner-authorized capability grants stored in owner-scoped settings."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import AuditLog, ChannelIdentity, Setting, User

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("core.security.capability_grants")
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)(?:\.(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?))*$"
)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MAX_TTL = timedelta(days=30)
_MAX_REQUEST_LIMIT = 10_000
_MAX_PERSISTENT_REQUEST_LIMIT = 1_000
_MAX_CAS_ATTEMPTS = 16
_RECORD_VERSION = 2
_GRANT_LOCKS: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()
_PROVIDER_CAPABILITY = "provider"
_PROVIDER_SCOPE_OPERATIONS = frozenset(
    {"register_metadata", "validate_synthetic", "propose_activation_approval"}
)


def _grant_lock(factory: Any, key: str) -> asyncio.Lock:
    """Serialize same-process sessions while DB CAS protects separate processes."""
    lock_key = (id(factory), key)
    lock = _GRANT_LOCKS.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        _GRANT_LOCKS[lock_key] = lock
    return lock


class CapabilityGrantError(ValueError):
    """A capability grant request is invalid or cannot be authorized."""


class CapabilityGrantDenied(CapabilityGrantError):
    """A capability grant is not valid for the requested action."""


class ProviderGrantScope(StrEnum):
    """Provider operations that may be granted; activation is deliberately absent."""

    REGISTER_METADATA = "register_metadata"
    VALIDATE_SYNTHETIC = "validate_synthetic"
    ACTIVATION_APPROVAL = "propose_activation_approval"


@dataclass(frozen=True, slots=True)
class GrantMetadata:
    """Inspectable, value-free grant metadata."""

    grant_id: str
    owner_id: str
    capability: str
    operation: str
    issued_at: datetime
    expires_at: datetime | None
    persistent: bool
    domains: tuple[str, ...] | None
    request_limit: int | None
    requests_used: int
    cost_limit: float | None
    cost_used: float
    revoked_at: datetime | None


class CapabilityGrantService:
    """Owner-gated grants with atomic counters and immediate durable revocation.

    ``Setting`` is reused because each grant has one owner-specific primary-key
    row. Immutable grant fields are hash-bound, and every counter/revoke update
    is a conditional compare-and-swap over the complete previous JSON value.
    """

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    async def grant_provider_scope(
        self,
        actor_id: str,
        scope: ProviderGrantScope | str,
        *,
        ttl: timedelta | None = None,
        persistent: bool = False,
        request_limit: int | None = None,
    ) -> GrantMetadata:
        """Create a bounded, owner-only grant for one provider administration scope.

        ``persistent`` means no expiry; it therefore requires a finite request
        limit of at most 1,000 and remains revocable. Expiring grants are limited
        to 30 days and 10,000 requests. Provider grants never authorize activation,
        new costs, or privilege expansion.
        """
        operation = _provider_scope_operation(scope)
        if not isinstance(persistent, bool):
            raise CapabilityGrantError("persistent must be a boolean")
        if persistent and ttl is not None:
            raise CapabilityGrantError("persistent grants must not specify a TTL")
        if not persistent and (
            not isinstance(ttl, timedelta) or not timedelta(0) < ttl <= _MAX_TTL
        ):
            raise CapabilityGrantError("grant lifetime must be positive and at most 30 days")
        if request_limit is not None and (
            isinstance(request_limit, bool)
            or not isinstance(request_limit, int)
            or request_limit < 1
            or request_limit > _MAX_REQUEST_LIMIT
        ):
            raise CapabilityGrantError("request limit must be a positive integer")
        if persistent and request_limit is None:
            raise CapabilityGrantError("persistent grants require a request limit")
        if not persistent and request_limit is None:
            raise CapabilityGrantError("provider grants require a request limit")
        if (
            persistent
            and request_limit is not None
            and request_limit > _MAX_PERSISTENT_REQUEST_LIMIT
        ):
            raise CapabilityGrantError("persistent request limit must be at most 1000")
        if not persistent and request_limit is not None and request_limit > _MAX_REQUEST_LIMIT:
            raise CapabilityGrantError("request limit must be at most 10000")
        if not isinstance(ttl, timedelta) and not persistent:
            raise CapabilityGrantError("grant lifetime must be positive and at most 30 days")
        now = _now()
        expires_at = None if persistent else now + ttl  # type: ignore[operator]
        grant_id = uuid.uuid4().hex
        async with self._deps.session_factory() as session:
            owner_id = await _require_owner(session, self._deps, actor_id)
            record = _new_record(
                grant_id=grant_id,
                owner_id=str(owner_id),
                capability=_PROVIDER_CAPABILITY,
                operation=operation,
                issued_at=now,
                expires_at=expires_at,
                persistent=persistent,
                domains=None,
                request_limit=request_limit,
                cost_limit=0.0,
            )
            key = _setting_key(str(owner_id), grant_id)
            if await session.get(Setting, key) is not None:
                raise CapabilityGrantError("grant identifier collision")
            session.add(Setting(key=key, value=record))
            session.add(
                AuditLog(
                    actor=str(owner_id),
                    action="capability.grant.created",
                    target=grant_id,
                    details={
                        "capability": _PROVIDER_CAPABILITY,
                        "operation": operation,
                        "persistent": persistent,
                        "expires_at": expires_at.isoformat() if expires_at is not None else None,
                    },
                )
            )
            await session.commit()
        log.info(
            "capability.grant.created",
            owner_id=str(owner_id),
            grant_id=grant_id,
            capability=_PROVIDER_CAPABILITY,
            operation=operation,
            persistent=persistent,
        )
        return _metadata(record)

    async def authorize_provider_scope(
        self,
        owner_id: str | uuid.UUID,
        grant_id: str,
        scope: ProviderGrantScope | str,
    ) -> GrantMetadata:
        """Consume one use of a provider scope grant at execution time.

        This is the execution-time check for provider administration. It never
        authorizes activation, new costs, or privilege expansion.
        """
        operation = _provider_scope_operation(scope)
        return await self.resolve(
            owner_id,
            grant_id,
            capability=_PROVIDER_CAPABILITY,
            operation=operation,
            cost=0.0,
        )

    async def grant(
        self,
        actor_id: str,
        *,
        capability: str,
        operation: str,
        ttl: timedelta,
        domains: list[str] | tuple[str, ...] | None = None,
        request_limit: int | None = None,
        cost_limit: float | None = None,
    ) -> GrantMetadata:
        """Create a grant only after checking the configured owner allowlist."""
        capability = _label(capability, "capability")
        operation = _label(operation, "operation")
        if not isinstance(ttl, timedelta) or not timedelta(0) < ttl <= _MAX_TTL:
            raise CapabilityGrantError("grant lifetime must be positive and at most 30 days")
        normalized_domains = _normalize_domains(domains)
        _validate_bounds(request_limit, cost_limit)
        now = _now()
        grant_id = uuid.uuid4().hex
        async with self._deps.session_factory() as session:
            owner_id = await _require_owner(session, self._deps, actor_id)
            expires_at = now + ttl
            record = _new_record(
                grant_id=grant_id,
                owner_id=str(owner_id),
                capability=capability,
                operation=operation,
                issued_at=now,
                expires_at=expires_at,
                persistent=False,
                domains=normalized_domains,
                request_limit=request_limit,
                cost_limit=cost_limit,
            )
            key = _setting_key(str(owner_id), grant_id)
            if await session.get(Setting, key) is not None:
                raise CapabilityGrantError("grant identifier collision")
            session.add(Setting(key=key, value=record))
            session.add(
                AuditLog(
                    actor=str(owner_id),
                    action="capability.grant.created",
                    target=grant_id,
                    details={
                        "capability": capability,
                        "operation": operation,
                        "expires_at": expires_at.isoformat(),
                    },
                )
            )
            await session.commit()
        log.info("capability.grant.created", owner_id=str(owner_id), grant_id=grant_id)
        return _metadata(record)

    async def resolve(
        self,
        owner_id: str | uuid.UUID,
        grant_id: str,
        *,
        capability: str,
        operation: str,
        domain: str | None = None,
        cost: float = 0.0,
    ) -> GrantMetadata:
        """Verify a grant and atomically consume one request and its cost budget."""
        owner = _owner_uuid(owner_id)
        _validate_grant_id(grant_id)
        capability = _label(capability, "capability")
        operation = _label(operation, "operation")
        normalized_domain = _normalize_domain(domain) if domain is not None else None
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            raise CapabilityGrantError("cost must be a finite non-negative number")
        request_cost = float(cost)
        if not math.isfinite(request_cost) or request_cost < 0:
            raise CapabilityGrantError("cost must be a finite non-negative number")

        key = _setting_key(str(owner), grant_id)
        lock = _grant_lock(self._deps.session_factory, key)
        async with lock:
            for attempt in range(_MAX_CAS_ATTEMPTS):
                try:
                    async with self._deps.session_factory() as session:
                        configured_owner = await _configured_owner_id(session, self._deps)
                        if configured_owner != owner:
                            raise CapabilityGrantDenied("grant is unavailable")
                        row = await session.get(Setting, key)
                        if row is None or not isinstance(row.value, dict):
                            raise CapabilityGrantDenied("grant is unavailable")
                        current = dict(row.value)
                        _verify_record(current, owner, grant_id)
                        _check_grant(
                            current,
                            capability=capability,
                            operation=operation,
                            domain=normalized_domain,
                            cost=request_cost,
                            now=_now(),
                        )
                        updated = dict(current)
                        updated["requests_used"] = int(current["requests_used"]) + 1
                        updated["cost_used"] = float(current["cost_used"]) + request_cost
                        result = await session.execute(
                            update(Setting)
                            .where(Setting.key == key, Setting.value == current)
                            .values(value=updated)
                        )
                        if getattr(result, "rowcount", 0) != 1:
                            await session.rollback()
                            continue
                        session.add(
                            AuditLog(
                                actor=str(owner),
                                action="capability.grant.used",
                                target=grant_id,
                                details={
                                    "capability": capability,
                                    "operation": operation,
                                    "requests_used": updated["requests_used"],
                                },
                            )
                        )
                        await session.commit()
                        return _metadata(updated)
                except OperationalError as exc:
                    if "locked" not in str(exc).lower() or attempt + 1 == _MAX_CAS_ATTEMPTS:
                        raise
                    await asyncio.sleep(min(0.005 * (attempt + 1), 0.05))
            raise CapabilityGrantDenied("grant changed concurrently; retry the operation")

    async def revoke(self, actor_id: str, grant_id: str) -> bool:
        """Atomically revoke an owned grant; subsequent resolutions fail immediately."""
        _validate_grant_id(grant_id)
        async with self._deps.session_factory() as session:
            owner = await _require_owner(session, self._deps, actor_id)
            key = _setting_key(str(owner), grant_id)
            lock = _grant_lock(self._deps.session_factory, key)
            async with lock:
                for _attempt in range(_MAX_CAS_ATTEMPTS):
                    row = await session.get(Setting, key)
                    if row is None or not isinstance(row.value, dict):
                        return False
                    current = dict(row.value)
                    try:
                        _verify_record(current, owner, grant_id)
                    except CapabilityGrantDenied:
                        return False
                    if current["revoked_at"] is not None:
                        return False
                    updated = {**current, "revoked_at": _now().isoformat()}
                    result = await session.execute(
                        update(Setting)
                        .where(Setting.key == key, Setting.value == current)
                        .values(value=updated)
                    )
                    if getattr(result, "rowcount", 0) != 1:
                        await session.rollback()
                        continue
                    session.add(
                        AuditLog(
                            actor=str(owner),
                            action="capability.grant.revoked",
                            target=grant_id,
                            details={"capability": current["capability"]},
                        )
                    )
                    await session.commit()
                    log.info("capability.grant.revoked", owner_id=str(owner), grant_id=grant_id)
                    return True
                raise CapabilityGrantError("grant changed concurrently; retry revocation")

    async def list_metadata(self, actor_id: str) -> list[GrantMetadata]:
        """List valid grant metadata for the configured owner, never payload data."""
        async with self._deps.session_factory() as session:
            owner = await _require_owner(session, self._deps, actor_id)
            prefix = f"capability-grant:{owner}:"
            rows = (
                await session.scalars(
                    select(Setting).where(Setting.key.like(f"{prefix}%")).order_by(Setting.key)
                )
            ).all()
            grants: list[GrantMetadata] = []
            for row in rows:
                if not isinstance(row.value, dict):
                    continue
                grant_id = row.key.removeprefix(prefix)
                try:
                    _verify_record(row.value, owner, grant_id)
                    grants.append(_metadata(dict(row.value)))
                except CapabilityGrantDenied:
                    continue
            return grants


def _new_record(
    *,
    grant_id: str,
    owner_id: str,
    capability: str,
    operation: str,
    issued_at: datetime,
    expires_at: datetime | None,
    persistent: bool,
    domains: list[str] | None,
    request_limit: int | None,
    cost_limit: float | None,
) -> dict[str, Any]:
    immutable: dict[str, Any] = {
        "version": _RECORD_VERSION,
        "grant_id": grant_id,
        "owner_id": owner_id,
        "capability": capability,
        "operation": operation,
        "issued_at": issued_at.isoformat(),
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
        "persistent": persistent,
        "domains": domains,
        "request_limit": request_limit,
        "cost_limit": cost_limit,
    }
    return {
        **immutable,
        "immutable_hash": _immutable_hash(immutable),
        "requests_used": 0,
        "cost_used": 0.0,
        "revoked_at": None,
    }


def _immutable_hash(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _verify_record(record: dict[str, Any], owner: uuid.UUID, grant_id: str) -> None:
    version = record.get("version")
    if version not in {1, _RECORD_VERSION}:
        raise CapabilityGrantDenied("grant is unavailable")
    immutable_keys: tuple[str, ...] = (
        "version",
        "grant_id",
        "owner_id",
        "capability",
        "operation",
        "issued_at",
        "expires_at",
        "domains",
        "request_limit",
        "cost_limit",
    )
    if version == _RECORD_VERSION:
        immutable_keys = (*immutable_keys[:8], "persistent", *immutable_keys[8:])
    expected_keys = {*immutable_keys, "immutable_hash", "requests_used", "cost_used", "revoked_at"}
    if set(record) != expected_keys:
        raise CapabilityGrantDenied("grant is unavailable")
    immutable = {key: record[key] for key in immutable_keys}
    digest = record.get("immutable_hash")
    try:
        expected_digest = _immutable_hash(immutable)
    except (TypeError, ValueError, UnicodeError):
        raise CapabilityGrantDenied("grant is unavailable") from None
    if (
        record.get("grant_id") != grant_id
        or record.get("owner_id") != str(owner)
        or (
            version == _RECORD_VERSION
            and (
                not isinstance(record.get("persistent"), bool)
                or (record.get("persistent") and record.get("expires_at") is not None)
                or (not record.get("persistent") and record.get("expires_at") is None)
            )
        )
        or not isinstance(digest, str)
        or not hmac.compare_digest(digest, expected_digest)
        or not isinstance(record.get("requests_used"), int)
        or record["requests_used"] < 0
        or isinstance(record.get("cost_used"), bool)
        or not isinstance(record.get("cost_used"), (int, float))
        or not math.isfinite(float(record["cost_used"]))
        or float(record["cost_used"]) < 0
    ):
        raise CapabilityGrantDenied("grant is unavailable")


def _check_grant(
    record: dict[str, Any],
    *,
    capability: str,
    operation: str,
    domain: str | None,
    cost: float,
    now: datetime,
) -> None:
    if record["revoked_at"] is not None:
        raise CapabilityGrantDenied("grant has been revoked")
    if record["expires_at"] is not None and _parse_datetime(record["expires_at"]) <= now:
        raise CapabilityGrantDenied("grant has expired")
    if record["capability"] != capability or record["operation"] != operation:
        raise CapabilityGrantDenied("grant does not cover this operation")
    if record["capability"] == _PROVIDER_CAPABILITY:
        if record["operation"] not in _PROVIDER_SCOPE_OPERATIONS:
            raise CapabilityGrantDenied("grant does not cover this operation")
        if cost != 0.0 or record["cost_limit"] != 0.0 or record["cost_used"] != 0.0:
            raise CapabilityGrantDenied("provider grants do not authorize new costs")
        if record["domains"] is not None:
            raise CapabilityGrantDenied("provider grants cannot expand domain scope")
        if record["request_limit"] is None or not 1 <= record["request_limit"] <= (
            _MAX_PERSISTENT_REQUEST_LIMIT if record.get("persistent") else _MAX_REQUEST_LIMIT
        ):
            raise CapabilityGrantDenied("provider grant bounds are invalid")
    allowed_domains = record["domains"]
    if allowed_domains is not None and (domain is None or domain not in allowed_domains):
        raise CapabilityGrantDenied("grant does not cover this domain")
    request_limit = record["request_limit"]
    if request_limit is not None and record["requests_used"] >= request_limit:
        raise CapabilityGrantDenied("grant request limit has been reached")
    cost_limit = record["cost_limit"]
    if cost_limit is not None and record["cost_used"] + cost > cost_limit:
        raise CapabilityGrantDenied("grant cost limit would be exceeded")


def _metadata(record: dict[str, Any]) -> GrantMetadata:
    domains = record["domains"]
    return GrantMetadata(
        grant_id=str(record["grant_id"]),
        owner_id=str(record["owner_id"]),
        capability=str(record["capability"]),
        operation=str(record["operation"]),
        issued_at=_parse_datetime(record["issued_at"]),
        expires_at=_parse_datetime(record["expires_at"]) if record.get("expires_at") else None,
        persistent=bool(record.get("persistent", False)),
        domains=tuple(domains) if domains is not None else None,
        request_limit=record["request_limit"],
        requests_used=int(record["requests_used"]),
        cost_limit=record["cost_limit"],
        cost_used=float(record["cost_used"]),
        revoked_at=_parse_datetime(record["revoked_at"]) if record["revoked_at"] else None,
    )


def _provider_scope_operation(scope: ProviderGrantScope | str) -> str:
    if isinstance(scope, ProviderGrantScope):
        return scope.value
    if isinstance(scope, str) and scope in _PROVIDER_SCOPE_OPERATIONS:
        return scope
    raise CapabilityGrantError("provider grant scope is invalid")


def _parse_datetime(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def _setting_key(owner_id: str, grant_id: str) -> str:
    return f"capability-grant:{owner_id}:{grant_id}"


def _owner_uuid(value: str | uuid.UUID) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise CapabilityGrantDenied("grant is unavailable") from None


def _validate_grant_id(grant_id: str) -> None:
    if not isinstance(grant_id, str) or not re.fullmatch(r"[0-9a-f]{32}", grant_id):
        raise CapabilityGrantError("grant identifier is invalid")


def _label(value: str, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise CapabilityGrantError(f"{name} must be an exact non-empty identifier")
    return value


def _normalize_domain(domain: str) -> str:
    if not isinstance(domain, str):
        raise CapabilityGrantError("domain is invalid")
    normalized = domain.rstrip(".").lower()
    if not _DOMAIN_RE.fullmatch(normalized):
        raise CapabilityGrantError("domain must be a hostname without scheme or path")
    return normalized


def _normalize_domains(domains: list[str] | tuple[str, ...] | None) -> list[str] | None:
    if domains is None:
        return None
    if not domains or len(domains) > 100:
        raise CapabilityGrantError("domain list must contain between 1 and 100 hostnames")
    normalized = sorted({_normalize_domain(domain) for domain in domains})
    return normalized


def _validate_bounds(request_limit: int | None, cost_limit: float | None) -> None:
    if request_limit is not None and (
        isinstance(request_limit, bool) or not isinstance(request_limit, int) or request_limit < 1
    ):
        raise CapabilityGrantError("request limit must be a positive integer")
    if cost_limit is not None and (
        isinstance(cost_limit, bool)
        or not isinstance(cost_limit, (int, float))
        or not math.isfinite(float(cost_limit))
        or cost_limit < 0
    ):
        raise CapabilityGrantError("cost limit must be a finite non-negative number")


async def _configured_owner_id(session: AsyncSession, deps: Deps) -> uuid.UUID:
    configured = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not configured:
        raise PermissionError("capability grants are owner-only")
    identity = await session.scalar(
        select(ChannelIdentity).where(
            ChannelIdentity.channel == "telegram",
            ChannelIdentity.channel_user_id == configured,
            ChannelIdentity.allowed.is_(True),
        )
    )
    user = await session.get(User, identity.user_id) if identity is not None else None
    if identity is None or user is None or user.role != "owner":
        raise PermissionError("capability grants are owner-only")
    return uuid.UUID(str(user.id))


async def _require_owner(session: AsyncSession, deps: Deps, actor_id: str) -> uuid.UUID:
    configured = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not actor_id or not configured or not hmac.compare_digest(actor_id, configured):
        raise PermissionError("capability grants are owner-only")
    return await _configured_owner_id(session, deps)


def _now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "CapabilityGrantDenied",
    "CapabilityGrantError",
    "CapabilityGrantService",
    "GrantMetadata",
    "ProviderGrantScope",
]
