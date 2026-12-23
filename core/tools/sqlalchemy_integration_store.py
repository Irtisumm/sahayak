"""SQLAlchemy persistence for reviewed, owner-scoped REST integrations."""

from __future__ import annotations

import hmac
import json
import math
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import (
    IntegrationConfig,
    IntegrationConfigHistory,
    reserve_integration_usage,
)
from core.tools.integration_registry import (
    IntegrationError,
    IntegrationLimits,
    IntegrationRecord,
    OperationSpec,
    canonical_config_hash,
)

_SECRET_URI_PATTERN = re.compile(r"^(secret|vault)://([A-Za-z0-9][A-Za-z0-9._:/-]{0,251})$")
_ALLOWED_STATES = {"inactive", "active", "disabled", "revoked"}
_ID_NAMESPACE = uuid.UUID("1922f4e0-404e-5e60-9cda-0cb1636f2c85")


class SqlAlchemyIntegrationStore:
    """Store integration records using caller-owned SQLAlchemy sessions."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, record: IntegrationRecord) -> IntegrationRecord:
        integration_uuid = _storage_uuid(record.id)
        owner_uuid = _parse_owner(record.owner_id)
        row = _row_from_record(record, integration_uuid, owner_uuid)
        async with self._transaction():
            self._session.add(row)
            await self._session.flush()
            self._session.add(_history_row(record, integration_uuid, "registered"))
            await self._session.flush()
        return record

    async def get(
        self, integration_id: str, *, owner_id: str | None = None
    ) -> IntegrationRecord | None:
        integration_uuid = _storage_uuid(integration_id)
        started = not self._session.in_transaction()
        try:
            row = await self._session.get(IntegrationConfig, integration_uuid)
            if row is None:
                return None
            if owner_id is not None:
                requested_owner = _parse_owner(owner_id)
                if row.owner_id != requested_owner:
                    return None
            return _record_from_row(row)
        finally:
            if started and self._session.in_transaction():
                await self._session.rollback()

    async def list(self) -> Sequence[IntegrationRecord]:
        started = not self._session.in_transaction()
        try:
            rows = (
                await self._session.scalars(
                    select(IntegrationConfig).order_by(IntegrationConfig.name)
                )
            ).all()
            return tuple(_record_from_row(row) for row in rows)
        finally:
            if started and self._session.in_transaction():
                await self._session.rollback()

    async def update(self, record: IntegrationRecord) -> IntegrationRecord:
        integration_uuid = _storage_uuid(record.id)
        owner_uuid = _parse_owner(record.owner_id)
        replacement = _row_from_record(record, integration_uuid, owner_uuid)
        async with self._transaction():
            query = select(IntegrationConfig).where(IntegrationConfig.id == integration_uuid)
            if self._session.get_bind().dialect.name == "postgresql":
                query = query.with_for_update()
            row = await self._session.scalar(query)
            if row is None or row.owner_id != owner_uuid:
                raise IntegrationError("not_found", "Integration was not found")
            if record.version <= row.config_version:
                raise IntegrationError("stale_config", "Integration version must increase")
            _assign_row(row, replacement)
            row.updated_at = datetime.now(UTC)
            await self._session.flush()
            self._session.add(_history_row(record, integration_uuid, _history_action(record)))
            await self._session.flush()
        return record

    async def reserve_execution(
        self,
        integration_id: str,
        *,
        owner_id: str,
        expected_config_hash: str,
        max_requests: int,
        window_seconds: int,
    ) -> bool:
        async with self._transaction():
            return await reserve_integration_usage(
                self._session,
                integration_id=_storage_uuid(integration_id),
                owner_id=_parse_owner(owner_id),
                expected_config_hash=expected_config_hash,
                max_requests=max_requests,
                window_seconds=window_seconds,
            )

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        if self._session.in_transaction():
            async with self._session.begin_nested():
                yield
        else:
            async with self._session.begin():
                yield


def _row_from_record(
    record: IntegrationRecord, integration_uuid: uuid.UUID, owner_uuid: uuid.UUID
) -> IntegrationConfig:
    if record.status not in _ALLOWED_STATES:
        raise IntegrationError("invalid_config", "Integration state is invalid")
    secret_id, scheme = _secret_id_for_storage(record.secret_ref)
    operations = [_operation_to_json(operation) for operation in record.operations]
    limits = _limits_to_json(record.limits)
    _validate_json_storage({"operations": operations, "limits": limits})
    canonical_hash = canonical_config_hash(record)
    if record.config_hash and not hmac.compare_digest(record.config_hash, canonical_hash):
        raise IntegrationError("stale_config", "Integration configuration hash does not match")
    digest = record.config_hash or canonical_hash
    lifecycle_state = "disabled" if record.status == "revoked" else record.status
    metadata: dict[str, Any] = {"registry_status": record.status}
    if scheme is not None:
        metadata["secret_ref_scheme"] = scheme
    return IntegrationConfig(
        id=integration_uuid,
        name=record.id,
        display_name=record.name,
        integration_type="api",
        provider=None,
        base_url=record.base_url,
        auth_method="secret_ref" if secret_id is not None else "none",
        secret_id=secret_id,
        capabilities=[],
        selected_operations=operations,
        permissions=[operation.operation_id for operation in record.operations],
        limits=limits,
        approval_required=True,
        timeout_seconds=max(1, int(record.limits.timeout_seconds)),
        max_concurrency=1,
        lifecycle_state=lifecycle_state,
        approved_hash=record.approved_hash,
        approved_at=_aware(record.approved_at),
        config_hash=digest,
        config_version=max(1, record.version),
        validation_status="valid",
        health_status="unknown",
        owner_id=owner_uuid,
        validation_result=metadata,
    )


def _record_from_row(row: IntegrationConfig) -> IntegrationRecord:
    metadata = row.validation_result if isinstance(row.validation_result, dict) else {}
    registry_status = metadata.get("registry_status", row.lifecycle_state)
    if (
        registry_status not in _ALLOWED_STATES
        or (registry_status == "revoked" and row.lifecycle_state != "disabled")
        or (registry_status != "revoked" and registry_status != row.lifecycle_state)
    ):
        raise IntegrationError("invalid_config", "Stored integration state is invalid")
    if not isinstance(row.selected_operations, list):
        raise IntegrationError("invalid_config", "Stored integration operations are invalid")
    operations = tuple(_operation_from_json(item) for item in row.selected_operations)
    limits = _limits_from_json(row.limits)
    secret_ref = _secret_ref_from_storage(
        row.auth_method, row.secret_id, metadata.get("secret_ref_scheme", "secret")
    )
    record = IntegrationRecord(
        id=row.name,
        name=row.display_name,
        owner_id=str(row.owner_id),
        base_url=row.base_url or "",
        secret_ref=secret_ref,
        operations=operations,
        limits=limits,
        status=cast(Any, registry_status),
        version=row.config_version,
        config_hash=row.config_hash,
        approved_hash=row.approved_hash,
        approved_at=_aware(row.approved_at),
    )
    if canonical_config_hash(record) != row.config_hash:
        raise IntegrationError("stale_config", "Stored integration config hash is invalid")
    return record


def _operation_to_json(operation: OperationSpec) -> dict[str, Any]:
    return {
        "operation_id": operation.operation_id,
        "method": operation.method,
        "path_template": operation.path_template,
        "parameters_schema": operation.parameters_schema,
        "reviewed_snippet": operation.reviewed_snippet,
    }


def _operation_from_json(value: Any) -> OperationSpec:
    if not isinstance(value, dict):
        raise IntegrationError("invalid_config", "Stored integration operation is invalid")
    try:
        operation_id = value["operation_id"]
        method = value["method"]
        path_template = value["path_template"]
        schema = value["parameters_schema"]
        snippet = value["reviewed_snippet"]
    except KeyError:
        raise IntegrationError(
            "invalid_config", "Stored integration operation is incomplete"
        ) from None
    if (
        not isinstance(operation_id, str)
        or not isinstance(method, str)
        or method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}
        or not isinstance(path_template, str)
        or not isinstance(schema, dict)
        or not isinstance(snippet, str)
    ):
        raise IntegrationError("invalid_config", "Stored integration operation is invalid")
    return OperationSpec(
        operation_id=operation_id,
        method=cast(Any, method),
        path_template=path_template,
        parameters_schema=schema,
        reviewed_snippet=snippet,
    )


def _limits_to_json(limits: IntegrationLimits) -> dict[str, int | float]:
    return {
        "timeout_seconds": limits.timeout_seconds,
        "max_request_bytes": limits.max_request_bytes,
        "max_response_bytes": limits.max_response_bytes,
        "max_requests_per_window": limits.max_requests_per_window,
        "window_seconds": limits.window_seconds,
    }


def _limits_from_json(value: Any) -> IntegrationLimits:
    if not isinstance(value, dict):
        raise IntegrationError("invalid_config", "Stored integration limits are invalid")
    try:
        timeout = value["timeout_seconds"]
        request_bytes = value["max_request_bytes"]
        response_bytes = value["max_response_bytes"]
        requests = value["max_requests_per_window"]
        window = value["window_seconds"]
    except KeyError:
        raise IntegrationError(
            "invalid_config", "Stored integration limits are incomplete"
        ) from None
    if (
        type(timeout) not in (int, float)
        or type(request_bytes) is not int
        or type(response_bytes) is not int
        or type(requests) is not int
        or type(window) is not int
    ):
        raise IntegrationError("invalid_config", "Stored integration limits are invalid")
    return IntegrationLimits(
        timeout_seconds=float(timeout),
        max_request_bytes=request_bytes,
        max_response_bytes=response_bytes,
        max_requests_per_window=requests,
        window_seconds=window,
    )


def _secret_id_for_storage(secret_ref: str | None) -> tuple[str | None, str | None]:
    if secret_ref is None:
        return None, None
    match = _SECRET_URI_PATTERN.fullmatch(secret_ref)
    if match is None:
        raise IntegrationError("invalid_config", "Integration credential reference is invalid")
    return match.group(2), match.group(1)


def _secret_ref_from_storage(auth_method: str, secret_id: str | None, scheme: Any) -> str | None:
    if auth_method == "none":
        if secret_id is not None:
            raise IntegrationError("invalid_config", "Stored integration credential is invalid")
        return None
    if auth_method != "secret_ref" or not secret_id or scheme not in {"secret", "vault"}:
        raise IntegrationError("invalid_config", "Stored integration credential is invalid")
    return f"{scheme}://{secret_id}"


def _history_row(
    record: IntegrationRecord, integration_uuid: uuid.UUID, action: str
) -> IntegrationConfigHistory:
    secret_id, scheme = _secret_id_for_storage(record.secret_ref)
    metadata = {
        "id": record.id,
        "name": record.name,
        "base_url": record.base_url,
        "auth_method": "secret_ref" if secret_id is not None else "none",
        "secret_ref_scheme": scheme,
        "operations": [_operation_to_json(operation) for operation in record.operations],
        "limits": _limits_to_json(record.limits),
        "status": record.status,
        "approved_hash": record.approved_hash,
    }
    _validate_json_storage(metadata)
    return IntegrationConfigHistory(
        integration_config_id=integration_uuid,
        safe_metadata=metadata,
        action=action,
        actor_id=None,
        approval_id=None,
        config_hash=record.config_hash or canonical_config_hash(record),
        config_version=max(1, record.version),
    )


def _history_action(record: IntegrationRecord) -> str:
    if record.status == "active":
        return "approved"
    if record.status == "disabled":
        return "disabled"
    if record.status == "revoked":
        return "revoked"
    return "updated"


def _assign_row(target: IntegrationConfig, source: IntegrationConfig) -> None:
    for field in (
        "name",
        "display_name",
        "integration_type",
        "provider",
        "base_url",
        "auth_method",
        "secret_id",
        "capabilities",
        "selected_operations",
        "permissions",
        "limits",
        "approval_required",
        "timeout_seconds",
        "max_concurrency",
        "lifecycle_state",
        "approved_hash",
        "approved_at",
        "config_hash",
        "config_version",
        "validation_status",
        "health_status",
        "owner_id",
        "validation_result",
    ):
        setattr(target, field, getattr(source, field))


def _storage_uuid(integration_id: str) -> uuid.UUID:
    if not isinstance(integration_id, str) or not integration_id.strip():
        raise IntegrationError("invalid_config", "Integration id is invalid")
    return uuid.uuid5(_ID_NAMESPACE, integration_id)


def _parse_owner(owner_id: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(owner_id)
    except (ValueError, TypeError, AttributeError):
        raise IntegrationError("invalid_config", "Integration owner id must be a UUID") from None
    if str(parsed) != owner_id:
        raise IntegrationError("invalid_config", "Integration owner id must be a canonical UUID")
    return parsed


def _validate_json_storage(value: Any) -> None:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        sanitized = json.loads(encoded)
    except (TypeError, ValueError):
        raise IntegrationError(
            "invalid_config", "Integration JSON configuration is invalid"
        ) from None

    def validate(item: Any) -> None:
        if item is None or type(item) in {bool, int, str}:
            return
        if type(item) is float:
            if math.isfinite(item):
                return
            raise IntegrationError("invalid_config", "Integration JSON number is invalid")
        if isinstance(item, list):
            for child in item:
                validate(child)
            return
        if isinstance(item, dict) and all(isinstance(key, str) for key in item):
            for child in item.values():
                validate(child)
            return
        raise IntegrationError("invalid_config", "Integration JSON contains an unsupported value")

    validate(sanitized)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
