"""Inactive-by-default, reviewed REST integrations with strict network boundaries.

The registry intentionally has no implicit persistence, secret store, DNS, or
transport implementation. Callers inject those capabilities explicitly.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import math
import re
import socket
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address
from typing import Any, Literal, Protocol
from urllib.parse import SplitResult, quote, urlsplit, urlunsplit

IntegrationStatus = Literal["inactive", "active", "disabled", "revoked"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]

MAX_TIMEOUT_SECONDS = 15.0
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
MAX_REQUESTS_PER_WINDOW = 100
MAX_WINDOW_SECONDS = 86_400
MAX_OPERATIONS = 32
MAX_SCHEMA_DEPTH = 12
MAX_SCHEMA_NODES = 256
_SECRET_REF_RE = re.compile(r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_OPERATION_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,99}$")
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_]*)\}")
_INTERNAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
    ".intranet",
    ".corp",
    ".test",
)
_ALLOWED_SCHEMA_KEYS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
}
_ALLOWED_SCHEMA_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}
_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|access[_-]?token|secret|password|credential)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/-]+=*")
_KEY_VALUE_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|secret|password)(\s*[:=]\s*)[^\s,;\"']+"
)


def _is_public_ip(address: IPv4Address | IPv6Address) -> bool:
    """Require globally routable unicast, excluding shared and special ranges."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_public_ip(address.ipv4_mapped)
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class IntegrationError(Exception):
    """Safe structured error; messages never contain URLs, credentials, or bodies."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class IntegrationNotFound(IntegrationError):
    def __init__(self) -> None:
        super().__init__("not_found", "Integration was not found")


class IntegrationStore(Protocol):
    """Injected persistence contract. Budget consumption must be atomic."""

    async def add(self, record: IntegrationRecord) -> IntegrationRecord: ...

    async def get(self, integration_id: str) -> IntegrationRecord | None: ...

    async def list(self) -> Sequence[IntegrationRecord]: ...

    async def update(self, record: IntegrationRecord) -> IntegrationRecord: ...

    async def reserve_execution(
        self,
        integration_id: str,
        *,
        owner_id: str,
        expected_config_hash: str,
        max_requests: int,
        window_seconds: int,
    ) -> bool:
        """Atomically recheck owner/active/hash and consume the usage-window budget."""
        ...


class ApprovalVerifier(Protocol):
    async def __call__(
        self, *, owner_id: str, integration_id: str, config_hash: str, approval_token: str
    ) -> bool: ...


class SecretResolver(Protocol):
    async def resolve(self, secret_ref: str) -> str: ...


class DnsResolver(Protocol):
    async def resolve(self, host: str, port: int) -> Sequence[str]: ...


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """One explicitly selected REST operation transcribed from a reviewed snippet."""

    operation_id: str
    method: HttpMethod
    path_template: str
    parameters_schema: dict[str, Any]
    reviewed_snippet: str


@dataclass(frozen=True, slots=True)
class IntegrationLimits:
    timeout_seconds: float = 5.0
    max_request_bytes: int = 16 * 1024
    max_response_bytes: int = 64 * 1024
    max_requests_per_window: int = 10
    window_seconds: int = 60


@dataclass(frozen=True, slots=True)
class IntegrationRecord:
    """Immutable integration config; credential material is never part of a record."""

    id: str
    name: str
    owner_id: str
    base_url: str
    secret_ref: str | None
    operations: tuple[OperationSpec, ...]
    limits: IntegrationLimits = IntegrationLimits()
    status: IntegrationStatus = "inactive"
    version: int = 0
    config_hash: str = ""
    approved_hash: str | None = None
    approved_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApprovalProposal:
    integration_id: str
    config_hash: str
    version: int


@dataclass(frozen=True, slots=True)
class TransportResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    final_url: str
    redirected: bool = False


class AsyncTransport(Protocol):
    """Single-hop contract for explicit hermetic test transports only.

    Live transports remain blocked until a verified implementation pins the socket
    to ``resolved_addresses`` while retaining URL Host/TLS SNI, and proves redirects
    cannot be followed or carry credentials to another origin.
    """

    test_only: bool

    async def request(
        self,
        *,
        method: HttpMethod,
        url: str,
        resolved_addresses: tuple[str, ...],
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: float,
        max_response_bytes: int,
        follow_redirects: Literal[False],
    ) -> TransportResponse: ...


class HttpxTransport:
    """Disabled live transport: standard hostname resolution is vulnerable to rebinding."""

    test_only = False

    async def request(
        self,
        *,
        method: HttpMethod,
        url: str,
        resolved_addresses: tuple[str, ...],
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: float,
        max_response_bytes: int,
        follow_redirects: Literal[False],
    ) -> TransportResponse:
        del method, url, resolved_addresses, headers, body, timeout_seconds
        del max_response_bytes, follow_redirects
        raise IntegrationError(
            "network_disabled",
            "Live integration transport is disabled until pinned-IP TLS is implemented",
        )


class SystemDnsResolver:
    """System resolver, only used when explicitly passed to a registry."""

    async def resolve(self, host: str, port: int) -> Sequence[str]:
        loop = asyncio.get_running_loop()
        results = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return tuple(dict.fromkeys(str(item[4][0]) for item in results))


class IntegrationRegistry:
    def __init__(
        self,
        store: IntegrationStore,
        *,
        transport: AsyncTransport,
        approval_verifier: ApprovalVerifier,
        secret_resolver: SecretResolver,
        dns_resolver: DnsResolver,
        loopback_test_hosts: frozenset[str] = frozenset(),
        allow_test_transport: bool = False,
    ) -> None:
        if not getattr(transport, "test_only", False):
            raise IntegrationError(
                "network_disabled",
                "Only explicitly marked hermetic test transports are currently supported",
            )
        if not allow_test_transport:
            raise IntegrationError(
                "execution_disabled",
                "Integration execution awaits atomic persistent leases and pinned-IP transport",
            )
        self._store = store
        self._transport = transport
        self._approval_verifier = approval_verifier
        self._secret_resolver = secret_resolver
        self._dns_resolver = dns_resolver
        self._loopback_test_hosts = frozenset(host.casefold() for host in loopback_test_hosts)
        self._allow_test_transport = allow_test_transport

    async def register(self, record: IntegrationRecord) -> IntegrationRecord:
        """Validate and store an inactive record from explicit reviewed snippets."""
        _validate_record(record, loopback_test_hosts=self._loopback_test_hosts)
        if record.status != "inactive" or record.version not in (0, 1):
            raise IntegrationError("invalid_state", "New integrations must start inactive")
        if await self._store.get(record.id) is not None:
            raise IntegrationError("duplicate_id", "Integration id already exists")
        candidate = replace(
            record,
            status="inactive",
            version=1,
            config_hash=canonical_config_hash(record),
            approved_hash=None,
            approved_at=None,
        )
        return await self._store.add(candidate)

    async def propose_approval(self, integration_id: str, *, owner_id: str) -> ApprovalProposal:
        record = await self._get_owned(integration_id, owner_id)
        self._assert_config_current(record)
        if record.status in ("disabled", "revoked"):
            raise IntegrationError(
                "invalid_state", "Disabled or revoked integrations cannot be approved"
            )
        return ApprovalProposal(record.id, record.config_hash, record.version)

    async def approve(
        self,
        proposal: ApprovalProposal,
        *,
        owner_id: str,
        approval_token: str,
    ) -> IntegrationRecord:
        record = await self._get_owned(proposal.integration_id, owner_id)
        self._assert_config_current(record)
        if record.version != proposal.version or not hmac.compare_digest(
            record.config_hash, proposal.config_hash
        ):
            raise IntegrationError(
                "stale_approval", "Integration changed after approval was proposed"
            )
        try:
            verified = bool(
                approval_token
                and await self._approval_verifier(
                    owner_id=owner_id,
                    integration_id=record.id,
                    config_hash=record.config_hash,
                    approval_token=approval_token,
                )
            )
        except Exception as exc:
            raise IntegrationError("approval_denied", "Owner approval was not verified") from exc
        if not verified:
            raise IntegrationError("approval_denied", "Owner approval was not verified")
        updated = replace(
            record,
            status="active",
            version=record.version + 1,
            approved_hash=record.config_hash,
            approved_at=datetime.now(UTC),
        )
        return await self._store.update(updated)

    async def disable(self, integration_id: str, *, owner_id: str) -> IntegrationRecord:
        record = await self._get_owned(integration_id, owner_id)
        if record.status in ("disabled", "revoked"):
            return record
        return await self._store.update(
            replace(record, status="disabled", version=record.version + 1)
        )

    async def revoke(self, integration_id: str, *, owner_id: str) -> IntegrationRecord:
        """Terminally revoke an integration; persistent stores must serialize with leases."""
        record = await self._get_owned(integration_id, owner_id)
        if record.status == "revoked":
            return record
        return await self._store.update(
            replace(record, status="revoked", version=record.version + 1)
        )

    async def execute(
        self,
        integration_id: str,
        operation_id: str,
        arguments: dict[str, JsonValue],
        *,
        owner_id: str,
    ) -> dict[str, JsonValue]:
        """Execute one selected operation with bounded I/O and redacted output."""
        record = await self._get_owned(integration_id, owner_id)
        self._assert_config_current(record)
        if (
            record.status != "active"
            or record.approved_hash is None
            or not hmac.compare_digest(record.config_hash, record.approved_hash)
        ):
            raise IntegrationError("not_approved", "Integration is inactive or approval is stale")
        operation = next(
            (item for item in record.operations if item.operation_id == operation_id), None
        )
        if operation is None:
            raise IntegrationError("operation_denied", "Operation is not allowlisted")
        validate_json_schema(arguments, operation.parameters_schema)

        if not self._allow_test_transport:
            raise IntegrationError(
                "network_disabled",
                "Live integrations are disabled until pinned-IP TLS transport is implemented",
            )
        parsed = _parse_base_url(record.base_url, self._loopback_test_hosts)
        resolved_addresses = await _validate_resolved_addresses(
            parsed.hostname or "",
            parsed.port or (443 if parsed.scheme == "https" else 80),
            self._dns_resolver,
            loopback_test_hosts=self._loopback_test_hosts,
            scheme=parsed.scheme,
        )
        url = _build_operation_url(record.base_url, operation, arguments)
        if not await self._store.reserve_execution(
            record.id,
            owner_id=record.owner_id,
            expected_config_hash=record.config_hash,
            max_requests=record.limits.max_requests_per_window,
            window_seconds=record.limits.window_seconds,
        ):
            raise IntegrationError(
                "execution_denied", "Integration state or budget was unavailable"
            )

        headers = {"accept": "application/json", "content-type": "application/json"}
        secrets: list[str] = []
        if record.secret_ref is not None:
            secret = await self._secret_resolver.resolve(record.secret_ref)
            if not secret:
                raise IntegrationError(
                    "secret_unavailable", "Integration credential is unavailable"
                )
            secrets.append(secret)
            headers["authorization"] = f"Bearer {secret}"
        try:
            body = json.dumps(
                arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
        except (TypeError, ValueError) as exc:
            raise IntegrationError("invalid_arguments", "Arguments are not valid JSON") from exc
        if len(body) > record.limits.max_request_bytes:
            raise IntegrationError(
                "request_too_large", "Integration request exceeded its size limit"
            )
        try:
            response = await asyncio.wait_for(
                self._transport.request(
                    method=operation.method,
                    url=url,
                    resolved_addresses=resolved_addresses,
                    headers=headers,
                    body=body,
                    timeout_seconds=record.limits.timeout_seconds,
                    max_response_bytes=record.limits.max_response_bytes,
                    follow_redirects=False,
                ),
                timeout=record.limits.timeout_seconds,
            )
        except IntegrationError:
            raise
        except TimeoutError as exc:
            raise IntegrationError("timeout", "Integration request timed out") from exc
        except Exception as exc:
            raise IntegrationError("transport_error", "Integration request failed") from exc

        if response.redirected or 300 <= response.status_code < 400:
            raise IntegrationError("redirect_denied", "Integration redirects are not allowed")
        if _url_origin(response.final_url) != _url_origin(url):
            raise IntegrationError("redirect_denied", "Integration origin changes are not allowed")
        await _validate_absolute_url(
            response.final_url,
            self._dns_resolver,
            loopback_test_hosts=self._loopback_test_hosts,
        )
        if len(response.body) > record.limits.max_response_bytes:
            raise IntegrationError(
                "response_too_large", "Integration response exceeded its size limit"
            )
        if not 200 <= response.status_code < 300:
            raise IntegrationError("upstream_error", "Integration returned an unsuccessful status")
        response_body = response.body
        for secret in secrets:
            if secret:
                response_body = response_body.replace(secret.encode("utf-8"), b"[REDACTED]")
        try:
            payload = json.loads(response_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrationError(
                "invalid_response", "Integration response was not valid JSON"
            ) from exc
        if not isinstance(payload, (dict, list, str, int, float, bool)) and payload is not None:
            raise IntegrationError(
                "invalid_response", "Integration response had an unsupported value"
            )
        return {
            "status": response.status_code,
            "data": _redact_value(payload, secrets),
            "content_type": _safe_content_type(response.headers.get("content-type", "")),
        }

    async def list_owned(self, *, owner_id: str) -> tuple[IntegrationRecord, ...]:
        items = (item for item in await self._store.list() if item.owner_id == owner_id)
        return tuple(sorted(items, key=lambda item: (item.name.casefold(), item.id)))

    async def _get_owned(self, integration_id: str, owner_id: str) -> IntegrationRecord:
        record = await self._get(integration_id)
        if not owner_id or not hmac.compare_digest(record.owner_id, owner_id):
            raise IntegrationNotFound()
        return record

    async def _get(self, integration_id: str) -> IntegrationRecord:
        record = await self._store.get(integration_id)
        if record is None:
            raise IntegrationNotFound()
        return record

    @staticmethod
    def _assert_config_current(record: IntegrationRecord) -> None:
        if not hmac.compare_digest(canonical_config_hash(record), record.config_hash):
            raise IntegrationError("stale_config", "Integration configuration hash does not match")


def canonical_config_hash(record: IntegrationRecord) -> str:
    """Stable approval fingerprint binding owner, host, secret ref, operations and limits."""
    payload = {
        "id": record.id,
        "name": record.name,
        "owner_id": record.owner_id,
        "base_url": record.base_url,
        "secret_ref": record.secret_ref,
        "operations": [
            {
                "operation_id": operation.operation_id,
                "method": operation.method,
                "path_template": operation.path_template,
                "parameters_schema": operation.parameters_schema,
                "reviewed_snippet": operation.reviewed_snippet,
            }
            for operation in record.operations
        ],
        "limits": {
            "timeout_seconds": record.limits.timeout_seconds,
            "max_request_bytes": record.limits.max_request_bytes,
            "max_response_bytes": record.limits.max_response_bytes,
            "max_requests_per_window": record.limits.max_requests_per_window,
            "window_seconds": record.limits.window_seconds,
        },
    }
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise IntegrationError(
            "invalid_config", "Integration configuration is not canonical JSON"
        ) from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_json_schema(value: JsonValue, schema: dict[str, Any]) -> None:
    """Validate the deliberately small JSON Schema subset used by operations."""
    _validate_schema_definition(schema)
    _validate_value(value, schema, path="$", depth=0)


def _validate_schema_definition(schema: Any) -> None:
    count = 0

    def visit(node: Any, depth: int) -> None:
        nonlocal count
        count += 1
        if count > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            raise IntegrationError(
                "invalid_schema", "Operation schema exceeds supported complexity"
            )
        if not isinstance(node, dict) or set(node) - _ALLOWED_SCHEMA_KEYS:
            raise IntegrationError("invalid_schema", "Operation schema uses unsupported keywords")
        kind = node.get("type")
        if kind not in _ALLOWED_SCHEMA_TYPES:
            raise IntegrationError("invalid_schema", "Operation schema requires a supported type")
        if kind == "object":
            properties = node.get("properties", {})
            required = node.get("required", [])
            if not isinstance(properties, dict) or not all(
                isinstance(key, str) for key in properties
            ):
                raise IntegrationError("invalid_schema", "Object properties must be a mapping")
            if not isinstance(required, list) or any(key not in properties for key in required):
                raise IntegrationError(
                    "invalid_schema", "Required keys must reference declared properties"
                )
            if node.get("additionalProperties", False) is not False:
                raise IntegrationError(
                    "invalid_schema", "Additional object properties must be disabled"
                )
            for child in properties.values():
                visit(child, depth + 1)
        elif kind == "array":
            if "items" not in node:
                raise IntegrationError("invalid_schema", "Array schema requires items")
            visit(node["items"], depth + 1)
        enum = node.get("enum")
        if enum is not None and (not isinstance(enum, list) or not enum):
            raise IntegrationError("invalid_schema", "enum must be a non-empty array")
        for name in ("minLength", "maxLength", "minItems", "maxItems"):
            if name in node and (type(node[name]) is not int or node[name] < 0):
                raise IntegrationError(
                    "invalid_schema", "Schema bounds must be non-negative integers"
                )
        for name in ("minimum", "maximum"):
            if name in node and (
                type(node[name]) not in (int, float) or not math.isfinite(node[name])
            ):
                raise IntegrationError(
                    "invalid_schema", "Numeric schema bounds must be finite numbers"
                )
        for minimum, maximum in (
            ("minLength", "maxLength"),
            ("minItems", "maxItems"),
            ("minimum", "maximum"),
        ):
            if minimum in node and maximum in node and node[minimum] > node[maximum]:
                raise IntegrationError("invalid_schema", "Schema minimum exceeds maximum")

    visit(schema, 0)


def _validate_value(value: Any, schema: dict[str, Any], *, path: str, depth: int) -> None:
    if depth > MAX_SCHEMA_DEPTH:
        raise IntegrationError("invalid_arguments", "Arguments exceed schema nesting depth")
    kind = schema["type"]
    matches = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "integer": type(value) is int,
        "number": type(value) in (int, float) and math.isfinite(value),
        "boolean": type(value) is bool,
        "null": value is None,
    }[kind]
    if not matches:
        raise IntegrationError("invalid_arguments", f"{path} does not match its declared type")
    if "enum" in schema and value not in schema["enum"]:
        raise IntegrationError("invalid_arguments", f"{path} is not an allowed value")
    if kind == "object":
        properties = schema.get("properties", {})
        if schema.get("additionalProperties", False) is not False or set(value) - set(properties):
            raise IntegrationError("invalid_arguments", f"{path} contains undeclared fields")
        missing = set(schema.get("required", [])) - set(value)
        if missing:
            raise IntegrationError("invalid_arguments", f"{path} is missing required fields")
        for key, child in value.items():
            _validate_value(child, properties[key], path=f"{path}.{key}", depth=depth + 1)
    elif kind == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10_000):
            raise IntegrationError("invalid_arguments", f"{path} has an invalid number of items")
        for index, item in enumerate(value):
            _validate_value(item, schema["items"], path=f"{path}[{index}]", depth=depth + 1)
    elif kind == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 100_000):
            raise IntegrationError("invalid_arguments", f"{path} has an invalid string length")
    elif kind in ("integer", "number"):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise IntegrationError(
                "invalid_arguments", f"{path} is outside the allowed numeric range"
            )


def _validate_record(record: IntegrationRecord, *, loopback_test_hosts: frozenset[str]) -> None:
    if not _ID_RE.fullmatch(record.id) or not record.name.strip() or len(record.name) > 120:
        raise IntegrationError("invalid_config", "Integration id or name is invalid")
    if not record.owner_id.strip() or len(record.owner_id) > 128:
        raise IntegrationError("invalid_config", "Integration owner is invalid")
    _parse_base_url(record.base_url, loopback_test_hosts)
    if record.secret_ref is not None and not _SECRET_REF_RE.fullmatch(record.secret_ref):
        raise IntegrationError("invalid_config", "Credential must be stored as a secret reference")
    if not record.operations or len(record.operations) > MAX_OPERATIONS:
        raise IntegrationError(
            "invalid_config", "Integration must have a bounded operation allowlist"
        )
    operation_ids: set[str] = set()
    for operation in record.operations:
        if (
            not _OPERATION_ID_RE.fullmatch(operation.operation_id)
            or operation.operation_id in operation_ids
        ):
            raise IntegrationError("invalid_config", "Operation ids must be unique identifiers")
        operation_ids.add(operation.operation_id)
        if operation.method not in _ALLOWED_METHODS:
            raise IntegrationError("invalid_config", "Operation method is not permitted")
        _validate_path_template(operation.path_template)
        if not operation.reviewed_snippet.strip() or len(operation.reviewed_snippet) > 8_000:
            raise IntegrationError(
                "invalid_config", "Each operation needs a bounded reviewed OpenAPI snippet"
            )
        if re.search(
            r"(?i)(api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*\S+",
            operation.reviewed_snippet,
        ):
            raise IntegrationError(
                "invalid_config", "Reviewed snippets must not contain credential values"
            )
        if not isinstance(operation.parameters_schema, dict):
            raise IntegrationError(
                "invalid_config", "Operation arguments must use an object schema"
            )
        _validate_schema_definition(operation.parameters_schema)
        if (
            operation.parameters_schema.get("type") != "object"
            or operation.parameters_schema.get("additionalProperties", False) is not False
        ):
            raise IntegrationError(
                "invalid_config", "Operation arguments must close unsupported fields"
            )
        path_parameters = set(_PATH_PARAM_RE.findall(operation.path_template))
        properties = operation.parameters_schema.get("properties", {})
        if not path_parameters <= set(properties):
            raise IntegrationError(
                "invalid_config", "Path parameters must be declared in the operation schema"
            )
        if not path_parameters <= set(operation.parameters_schema.get("required", [])):
            raise IntegrationError("invalid_config", "Path parameters must be required")
        if any(properties[name].get("type") != "string" for name in path_parameters):
            raise IntegrationError("invalid_config", "Path parameters must be strings")
    _validate_limits(record.limits)


def _validate_limits(limits: IntegrationLimits) -> None:
    if (
        not math.isfinite(limits.timeout_seconds)
        or not 0.1 <= limits.timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise IntegrationError("invalid_config", "Integration timeout exceeds the supported bounds")
    if not 1 <= limits.max_request_bytes <= MAX_REQUEST_BYTES:
        raise IntegrationError(
            "invalid_config", "Integration request size limit is outside supported bounds"
        )
    if not 1 <= limits.max_response_bytes <= MAX_RESPONSE_BYTES:
        raise IntegrationError(
            "invalid_config", "Integration response size limit is outside supported bounds"
        )
    if not 1 <= limits.max_requests_per_window <= MAX_REQUESTS_PER_WINDOW:
        raise IntegrationError(
            "invalid_config", "Integration request count limit is outside supported bounds"
        )
    if not 1 <= limits.window_seconds <= MAX_WINDOW_SECONDS:
        raise IntegrationError(
            "invalid_config", "Integration request window is outside supported bounds"
        )


def _validate_path_template(path: str) -> None:
    if (
        not path.startswith("/")
        or path.startswith("//")
        or "?" in path
        or "#" in path
        or "\\" in path
        or "%" in path
        or any(ord(char) < 32 for char in path)
    ):
        raise IntegrationError("invalid_config", "Operation path template is invalid")
    stripped = _PATH_PARAM_RE.sub("parameter", path)
    if (
        "{" in stripped
        or "}" in stripped
        or any(part in (".", "..") for part in stripped.split("/"))
    ):
        raise IntegrationError("invalid_config", "Operation path template contains unsafe segments")


def _parse_base_url(base_url: str, loopback_test_hosts: frozenset[str]) -> SplitResult:
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise IntegrationError("invalid_target", "Integration target URL is malformed") from exc
    if (
        not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(char) < 32 for char in base_url)
        or parsed.path not in ("", "/")
    ):
        raise IntegrationError(
            "invalid_target", "Integration target URL contains unsafe components"
        )
    host = host.casefold().rstrip(".")
    if host in ("localhost",) or host.endswith(_INTERNAL_SUFFIXES):
        if not _is_allowed_loopback_fixture(host, parsed.scheme, loopback_test_hosts):
            raise IntegrationError("target_denied", "Local and internal targets are not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        fixture_allowed = _is_allowed_loopback_fixture(host, parsed.scheme, loopback_test_hosts)
        if not _is_public_ip(address) and not fixture_allowed:
            raise IntegrationError("target_denied", "Non-public IP targets are not allowed")
        if fixture_allowed and not address.is_loopback:
            raise IntegrationError(
                "target_denied", "Only loopback test targets may use the fixture exception"
            )
    elif parsed.scheme == "http":
        raise IntegrationError("target_denied", "HTTPS is required")
    if parsed.scheme not in ("https", "http"):
        raise IntegrationError("target_denied", "Only HTTPS targets are allowed")
    if parsed.scheme == "http" and not _is_allowed_loopback_fixture(
        host, parsed.scheme, loopback_test_hosts
    ):
        raise IntegrationError("target_denied", "HTTPS is required")
    if port is not None and not 1 <= port <= 65535:
        raise IntegrationError("invalid_target", "Integration target port is invalid")
    return parsed


def _is_allowed_loopback_fixture(host: str, scheme: str, allowed_hosts: frozenset[str]) -> bool:
    if scheme != "http" or host not in allowed_hosts:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _validate_resolved_addresses(
    host: str,
    port: int,
    resolver: DnsResolver,
    *,
    loopback_test_hosts: frozenset[str],
    scheme: str,
) -> tuple[str, ...]:
    normalized_host = host.casefold().rstrip(".")
    addresses = await resolver.resolve(host, port)
    if not addresses:
        raise IntegrationError("target_denied", "Integration target did not resolve")
    fixture_allowed = _is_allowed_loopback_fixture(normalized_host, scheme, loopback_test_hosts)
    for raw_address in addresses:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise IntegrationError(
                "target_denied", "Integration target resolved to an invalid address"
            ) from exc
        if fixture_allowed:
            if not address.is_loopback:
                raise IntegrationError(
                    "target_denied", "Loopback fixture resolved outside loopback"
                )
        elif not _is_public_ip(address):
            raise IntegrationError(
                "target_denied", "Integration target resolved to a non-public address"
            )
    return tuple(addresses)


async def _validate_absolute_url(
    url: str,
    resolver: DnsResolver,
    *,
    loopback_test_hosts: frozenset[str],
) -> None:
    parsed = _parse_base_url(_origin_from_url(url), loopback_test_hosts)
    await _validate_resolved_addresses(
        parsed.hostname or "",
        parsed.port or (443 if parsed.scheme == "https" else 80),
        resolver,
        loopback_test_hosts=loopback_test_hosts,
        scheme=parsed.scheme,
    )


def _url_origin(url: str) -> tuple[str, str, int]:
    """Return a normalized HTTP origin, including its effective default port."""
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.casefold()
        host = parsed.hostname
        port = parsed.port
        if (
            scheme not in ("http", "https")
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or any(ord(char) < 32 for char in url)
        ):
            raise ValueError("invalid origin")
        normalized_host = host.rstrip(".").encode("idna").decode("ascii").casefold()
        try:
            normalized_host = ipaddress.ip_address(normalized_host).compressed
        except ValueError:
            pass
        effective_port = port if port is not None else (443 if scheme == "https" else 80)
        if not 1 <= effective_port <= 65535:
            raise ValueError("invalid port")
        return scheme, normalized_host, effective_port
    except (UnicodeError, ValueError) as exc:
        raise IntegrationError("invalid_target", "Transport returned an invalid final URL") from exc


def _origin_from_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if not parsed.hostname:
            raise ValueError("missing hostname")
        return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    except ValueError as exc:
        raise IntegrationError("invalid_target", "Transport returned an invalid final URL") from exc


def _build_operation_url(
    base_url: str, operation: OperationSpec, arguments: dict[str, JsonValue]
) -> str:
    path = operation.path_template
    for name in _PATH_PARAM_RE.findall(path):
        value = arguments.get(name)
        if not isinstance(value, str) or not value:
            raise IntegrationError("invalid_arguments", "Path parameter must be a non-empty string")
        path = path.replace("{" + name + "}", quote(value, safe=""))
    parsed = urlsplit(base_url)
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _redact_value(value: Any, secrets: Sequence[str], *, key: str = "") -> JsonValue:
    if _SENSITIVE_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(item_key): _redact_value(item, secrets, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, str):
        result = value
        for secret in secrets:
            if secret:
                result = result.replace(secret, "[REDACTED]")
        result = _BEARER_RE.sub(r"\1[REDACTED]", result)
        result = _KEY_VALUE_RE.sub(r"\1\2[REDACTED]", result)
        return result[:20_000]
    if value is None:
        return None
    if type(value) is bool:
        return value
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return "[UNSUPPORTED]"


def _safe_content_type(value: str) -> str:
    media_type = value.split(";", 1)[0].strip().lower()
    if re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", media_type):
        return media_type[:128]
    return "application/json"
