"""SQLAlchemy persistence adapter for provider lifecycle records."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select, text
from sqlalchemy import update as sql_update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ProviderConfig as ProviderConfigRow
from core.db.models import ProviderConfigHistory, User
from core.models.provider_registry import (
    ConcurrentProviderUpdate,
    PricingMetadata,
    ProviderConfig,
    ProviderConfigProtocol,
    ProviderNotFound,
    ProviderRegistryError,
    ProviderStatus,
    canonical_config_hash,
)

_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_SECRET_URI_PATTERN = re.compile(r"^(secret|vault)://([A-Za-z0-9][A-Za-z0-9._:/-]{0,251})$")
_ALLOWED_PROVIDER_TYPES = {"llm", "embedding", "image", "audio", "rerank", "other", "custom"}
_ALLOWED_STATES = {
    "registered",
    "pending_validation",
    "validated",
    "active",
    "fallback",
    "disabled",
    "unhealthy",
    "revoked",
}


class ProviderRepositoryError(ProviderRegistryError):
    """Repository input or persisted provider record is invalid."""


class ProviderRepository:
    """Owner-scoped async repository using caller-owned SQLAlchemy sessions.

    Provider service identifiers are canonical UUID strings, matching the ORM
    primary key. Reads performed outside a caller transaction close only the
    implicit read transaction they started; explicit caller transactions remain
    untouched.
    """

    def __init__(self, session: AsyncSession, owner_id: uuid.UUID | str) -> None:
        self._session = session
        self._owner_id = _parse_uuid(owner_id, "owner id")

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Begin an atomic unit, nesting safely within a caller transaction."""
        if self._session.in_transaction():
            async with self._session.begin_nested():
                yield
        else:
            async with self._session.begin():
                yield

    async def add(self, provider: ProviderConfig) -> ProviderConfig:
        """Insert provider metadata and an append-only safe history snapshot."""
        row = self._row_from_provider(provider)
        self._session.add(row)
        await self._session.flush()
        await self._append_history(provider, row.id, "registered")
        await self._session.flush()
        return provider

    async def get(self, provider_id: str) -> ProviderConfig | None:
        """Get one provider by canonical service UUID, scoped to this owner."""
        provider_uuid = _parse_provider_id(provider_id)
        started = not self._session.in_transaction()
        try:
            row = await self._session.scalar(
                select(ProviderConfigRow).where(
                    ProviderConfigRow.id == provider_uuid,
                    ProviderConfigRow.owner_id == self._owner_id,
                )
            )
            if row is None:
                return None
            history = await self._latest_history(row.id)
            return self._provider_from_row(row, history)
        finally:
            if started and self._session.in_transaction():
                await self._session.rollback()

    async def list(self) -> Sequence[ProviderConfig]:
        """List this owner's records with stable canonical UUID service IDs."""
        started = not self._session.in_transaction()
        try:
            rows = (
                await self._session.scalars(
                    select(ProviderConfigRow)
                    .where(ProviderConfigRow.owner_id == self._owner_id)
                    .order_by(ProviderConfigRow.id)
                )
            ).all()
            providers: list[ProviderConfig] = []
            for row in rows:
                history = await self._latest_history(row.id)
                providers.append(self._provider_from_row(row, history))
            return tuple(providers)
        finally:
            if started and self._session.in_transaction():
                await self._session.rollback()

    async def update(
        self, provider: ProviderConfig, *, expected_version: int | None = None
    ) -> ProviderConfig:
        """Update one owned provider with an atomic config-version CAS."""
        provider_uuid = _parse_provider_id(provider.id)
        row = await self._session.scalar(
            select(ProviderConfigRow).where(
                ProviderConfigRow.id == provider_uuid,
                ProviderConfigRow.owner_id == self._owner_id,
            )
        )
        if row is None:
            raise ProviderNotFound("provider not found")
        current_version = row.config_version
        if expected_version is None:
            expected_version = current_version
        if current_version != expected_version:
            raise ConcurrentProviderUpdate("provider was changed by another update")
        if provider.version <= expected_version:
            raise ProviderRepositoryError("provider version must increase on update")

        replacement = self._row_from_provider(provider)
        values = {
            field: getattr(replacement, field)
            for field in (
                "name",
                "display_name",
                "provider",
                "provider_type",
                "base_url",
                "model",
                "auth_method",
                "secret_id",
                "capabilities",
                "context_window_tokens",
                "max_output_tokens",
                "timeout_seconds",
                "max_concurrency",
                "price_input_per_million",
                "price_output_per_million",
                "price_currency",
                "price_verified",
                "price_reviewed_at",
                "lifecycle_state",
                "fallback_order",
                "config_hash",
                "config_version",
                "validation_status",
                "validated_at",
                "validation_result",
                "health_status",
            )
        }
        values["updated_at"] = datetime.now(UTC)
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                sql_update(ProviderConfigRow)
                .where(
                    ProviderConfigRow.id == provider_uuid,
                    ProviderConfigRow.owner_id == self._owner_id,
                    ProviderConfigRow.config_version == expected_version,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            ),
        )
        if result.rowcount != 1:
            raise ConcurrentProviderUpdate("provider was changed by another update")

        self._session.expire(row)
        await self._append_history(provider, provider_uuid, "updated")
        await self._session.flush()
        return provider

    @asynccontextmanager
    async def activation_transaction(self) -> AsyncIterator[None]:
        """Serialize activation using a database-owned lock for this owner.

        PostgreSQL uses a transaction-scoped advisory lock. SQLite's no-op UPDATE
        takes its database writer lock, which serializes writers across sessions
        and processes without relying on a process-local mutex. Other dialects
        fail closed because this adapter has no portable lock implementation for
        them.
        """
        dialect_name = self._session.get_bind().dialect.name
        if dialect_name not in {"postgresql", "sqlite"}:
            raise ProviderRepositoryError(
                f"activation serialization is unsupported for database dialect {dialect_name!r}"
            )

        async with self.transaction():
            if dialect_name == "postgresql":
                lock_key = int.from_bytes(
                    hashlib.sha256(self._owner_id.bytes).digest()[:8],
                    byteorder="big",
                    signed=True,
                )
                await self._session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key}
                )
            else:
                await self._session.execute(
                    sql_update(User)
                    .where(User.id == self._owner_id)
                    .values(id=User.id)
                    .execution_options(synchronize_session=False)
                )
            yield

    async def _latest_history(self, provider_id: uuid.UUID) -> ProviderConfigHistory | None:
        return await self._session.scalar(
            select(ProviderConfigHistory)
            .where(ProviderConfigHistory.provider_config_id == provider_id)
            .order_by(ProviderConfigHistory.config_version.desc())
            .limit(1)
        )

    def _row_from_provider(self, provider: ProviderConfig) -> ProviderConfigRow:
        provider_uuid = _parse_provider_id(provider.id)
        if provider.provider_type not in _ALLOWED_PROVIDER_TYPES:
            raise ProviderRepositoryError("provider type is unsupported by the provider schema")
        secret_id = _secret_id_for_storage(provider.auth_method, provider.secret_id)
        state = _validate_state(provider.status)
        return ProviderConfigRow(
            id=provider_uuid,
            name=provider.name,
            display_name=provider.name,
            provider=provider.provider_type,
            provider_type=provider.provider_type,
            base_url=provider.base_url,
            model=provider.model_id,
            auth_method=provider.auth_method,
            secret_id=secret_id,
            capabilities=list(provider.capabilities),
            context_window_tokens=provider.context_window,
            max_output_tokens=provider.max_output_tokens,
            timeout_seconds=provider.timeout_seconds,
            max_concurrency=provider.concurrency_limit,
            price_input_per_million=provider.pricing.input_per_million_usd,
            price_output_per_million=provider.pricing.output_per_million_usd,
            price_currency="USD",
            price_verified=provider.pricing.approved,
            price_reviewed_at=_aware(provider.pricing.reviewed_at),
            lifecycle_state=state,
            fallback_order=provider.fallback_priority,
            config_hash=provider.config_hash or canonical_config_hash(provider),
            config_version=max(1, provider.version),
            validation_status=_validation_status(state, provider.validated_at),
            validated_at=_aware(provider.validated_at),
            validation_result=_safe_validation_metadata(provider),
            health_status=_health_status(state),
            owner_id=self._owner_id,
        )

    def _assign_provider(self, row: ProviderConfigRow, provider: ProviderConfig) -> None:
        replacement = self._row_from_provider(provider)
        for field in (
            "name",
            "display_name",
            "provider",
            "provider_type",
            "base_url",
            "model",
            "auth_method",
            "secret_id",
            "capabilities",
            "context_window_tokens",
            "max_output_tokens",
            "timeout_seconds",
            "max_concurrency",
            "price_input_per_million",
            "price_output_per_million",
            "price_currency",
            "price_verified",
            "price_reviewed_at",
            "lifecycle_state",
            "fallback_order",
            "config_hash",
            "config_version",
            "validation_status",
            "validated_at",
            "validation_result",
            "health_status",
        ):
            setattr(row, field, getattr(replacement, field))
        row.updated_at = datetime.now(UTC)

    async def _append_history(
        self, provider: ProviderConfig, provider_uuid: uuid.UUID, action: str
    ) -> None:
        pricing = provider.pricing
        safe_metadata = {
            "name": provider.name,
            "provider_type": provider.provider_type,
            "base_url": provider.base_url,
            "model_id": provider.model_id,
            "auth_method": provider.auth_method,
            "secret_ref_scheme": _secret_ref_scheme(provider.auth_method, provider.secret_id),
            "capabilities": list(provider.capabilities),
            "context_window": provider.context_window,
            "max_output_tokens": provider.max_output_tokens,
            "timeout_seconds": provider.timeout_seconds,
            "concurrency_limit": provider.concurrency_limit,
            "pricing": {
                "input_per_million_usd": pricing.input_per_million_usd,
                "output_per_million_usd": pricing.output_per_million_usd,
                "reviewed_by": pricing.reviewed_by,
                "reviewed_at": _aware(pricing.reviewed_at).isoformat(),
                "approved": pricing.approved,
            },
            "status": provider.status,
            "fallback_priority": provider.fallback_priority,
        }
        digest = provider.config_hash or canonical_config_hash(provider)
        self._session.add(
            ProviderConfigHistory(
                provider_config_id=provider_uuid,
                safe_metadata=safe_metadata,
                action=action,
                actor_id=None,
                approval_id=None,
                config_hash=digest,
                config_version=max(1, provider.version),
            )
        )

    def _provider_from_row(
        self, row: ProviderConfigRow, history: ProviderConfigHistory | None
    ) -> ProviderConfig:
        metadata = (
            history.safe_metadata if history and isinstance(history.safe_metadata, dict) else {}
        )
        pricing_record = metadata.get("pricing", {})
        if not isinstance(pricing_record, dict):
            pricing_record = {}
        reviewed_at = _parse_datetime(pricing_record.get("reviewed_at")) or row.price_reviewed_at
        if reviewed_at is None:
            reviewed_at = datetime.fromtimestamp(0, tz=UTC)
        reviewed_by = pricing_record.get("reviewed_by")
        if not isinstance(reviewed_by, str) or not reviewed_by:
            reviewed_by = str(self._owner_id)
        input_price = row.price_input_per_million
        output_price = row.price_output_per_million
        if input_price is None or output_price is None:
            raise ProviderRepositoryError("provider pricing metadata is incomplete")
        state = _validate_state(row.lifecycle_state)
        secret_scheme = metadata.get("secret_ref_scheme")
        if not isinstance(secret_scheme, str) or secret_scheme not in {"secret", "vault"}:
            secret_scheme = "secret"
        secret_ref = _secret_ref_from_storage(row.auth_method, row.secret_id, secret_scheme)
        capabilities = row.capabilities
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            raise ProviderRepositoryError("provider capability metadata is invalid")
        if not row.base_url or not row.model:
            raise ProviderRepositoryError("provider endpoint or model metadata is missing")
        return ProviderConfig(
            id=str(row.id),
            name=row.name,
            provider_type=row.provider_type,
            base_url=row.base_url,
            model_id=row.model,
            auth_method=row.auth_method,  # type: ignore[arg-type]
            secret_id=secret_ref,
            capabilities=tuple(capabilities),
            context_window=row.context_window_tokens,
            max_output_tokens=row.max_output_tokens,
            timeout_seconds=float(row.timeout_seconds),
            concurrency_limit=row.max_concurrency,
            pricing=PricingMetadata(
                input_per_million_usd=float(input_price),
                output_per_million_usd=float(output_price),
                reviewed_by=reviewed_by,
                reviewed_at=_aware(reviewed_at),
                approved=row.price_verified,
            ),
            status=state,
            fallback_priority=row.fallback_order or 0,
            config_hash=row.config_hash,
            version=row.config_version,
            validated_at=_aware(row.validated_at) if row.validated_at else None,
        )


def _parse_uuid(value: uuid.UUID | str, field: str) -> uuid.UUID:
    try:
        parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ProviderRepositoryError(f"{field} must be a UUID") from None
    return parsed


def _parse_provider_id(provider_id: str) -> uuid.UUID:
    if not isinstance(provider_id, str) or not _ID_PATTERN.fullmatch(provider_id):
        raise ProviderRepositoryError("provider id must be a canonical UUID")
    parsed = _parse_uuid(provider_id, "provider id")
    if str(parsed) != provider_id:
        raise ProviderRepositoryError("provider id must be a canonical UUID")
    return parsed


def _secret_id_for_storage(auth_method: str, secret_ref: str | None) -> str | None:
    if auth_method == "none":
        if secret_ref is not None:
            raise ProviderRepositoryError("unauthenticated provider cannot reference a secret")
        return None
    if auth_method != "secret_ref" or not isinstance(secret_ref, str):
        raise ProviderRepositoryError("provider secret reference is invalid")
    match = _SECRET_URI_PATTERN.fullmatch(secret_ref)
    if match is None:
        raise ProviderRepositoryError("provider secret reference is invalid")
    return match.group(2)


def _secret_ref_scheme(auth_method: str, secret_ref: str | None) -> str:
    if auth_method != "secret_ref" or secret_ref is None:
        return "none"
    match = _SECRET_URI_PATTERN.fullmatch(secret_ref)
    if match is None:
        raise ProviderRepositoryError("provider secret reference is invalid")
    return match.group(1)


def _secret_ref_from_storage(
    auth_method: str, secret_id: str | None, scheme: str = "secret"
) -> str | None:
    if auth_method == "none":
        if secret_id is not None:
            raise ProviderRepositoryError("unauthenticated provider contains a secret reference")
        return None
    if auth_method != "secret_ref" or not secret_id:
        raise ProviderRepositoryError("provider secret reference is missing")
    return f"{scheme}://{secret_id}"


def _validate_state(state: str) -> ProviderStatus:
    if state not in _ALLOWED_STATES:
        raise ProviderRepositoryError("provider lifecycle state is unsupported")
    return cast(ProviderStatus, state)


def _validation_status(state: str, validated_at: datetime | None) -> str:
    if state == "unhealthy":
        return "invalid"
    if validated_at is not None or state in {"validated", "active", "fallback"}:
        return "valid"
    return "unvalidated"


def _health_status(state: str) -> str:
    if state in {"validated", "active", "fallback"}:
        return "healthy"
    if state == "unhealthy":
        return "unhealthy"
    return "unknown"


def _safe_validation_metadata(provider: ProviderConfigProtocol) -> dict[str, str]:
    result: dict[str, str] = {"lifecycle_state": str(provider.status)}
    if provider.auth_method == "secret_ref" and provider.secret_id is not None:
        scheme = provider.secret_id.partition("://")[0]
        if scheme in {"secret", "vault"}:
            result["secret_scheme"] = scheme
    return result


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.fromtimestamp(0, tz=UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _aware(parsed)
