"""Disabled-by-default, reviewed remote MCP client adapter.

The adapter deliberately contains no network implementation and imports no MCP
SDK. A caller must inject a transport that implements the small protocol below;
the transport must enforce the supplied timeout and response cap while reading,
and must not follow redirects. Only JSON-RPC payloads and schemas are handled
here: server-provided code is never evaluated.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_REQUEST_BYTES = 64 * 1024
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
_SECRET_REF_PATTERN = re.compile(r"^secret://[A-Za-z0-9][A-Za-z0-9_./-]{0,254}$")
_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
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


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_public_address(address.ipv4_mapped)
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class RemoteMCPError(RuntimeError):
    """A safe, user-facing remote MCP failure."""


@dataclass
class RemoteMCPServerConfig:
    """Reviewed settings for one remote server; credentials are secret refs only."""

    name: str
    endpoint: str
    namespace: str
    allowed_tools: Mapping[str, Mapping[str, Any]]
    enabled: bool = False
    auth_secret_ref: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        if not _NAME_PATTERN.fullmatch(self.name):
            raise ValueError("invalid remote MCP server name")
        if not _NAME_PATTERN.fullmatch(self.namespace):
            raise ValueError("invalid remote MCP namespace")
        if not self.allowed_tools:
            raise ValueError("remote MCP tool allowlist must not be empty")
        if not isinstance(self.allowed_tools, Mapping):
            raise ValueError("remote MCP tool allowlist must be a mapping")
        for name, schema in self.allowed_tools.items():
            if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
                raise ValueError("invalid allowlisted remote MCP tool name")
            _validate_schema_definition(schema)
        if self.auth_secret_ref is not None and not _SECRET_REF_PATTERN.fullmatch(
            self.auth_secret_ref
        ):
            raise ValueError("auth must use a secret:// reference")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be between 0 and 120")
        if self.max_request_bytes < 1 or self.max_response_bytes < 1:
            raise ValueError("request and response byte limits must be positive")
        # Endpoint validation is deferred to client construction so injected
        # test transports can explicitly opt into loopback endpoints.
        self.endpoint = self.endpoint.strip()


@dataclass(frozen=True)
class RemoteTool:
    """A discovered tool that exactly matches reviewed metadata."""

    name: str
    server_tool_name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class TransportResponse:
    """Bounded HTTP response returned by an injected transport."""

    status_code: int
    body: bytes
    final_url: str


class RemoteMCPTransport(Protocol):
    """Test-only transport contract; real network transport is deliberately disabled.

    A future production adapter must connect only to one of the supplied resolved
    addresses while retaining endpoint Host and TLS SNI, and must not follow
    redirects. The client rejects transports not explicitly marked test-only.
    """

    test_only: bool
    allow_loopback: bool

    def resolve_public_addresses(self, host: str, port: int) -> Sequence[str]: ...

    async def post(
        self,
        endpoint: str,
        body: bytes,
        *,
        headers: Mapping[str, str],
        timeout_seconds: float,
        max_response_bytes: int,
        allow_redirects: bool,
        resolved_addresses: Sequence[str],
    ) -> TransportResponse: ...


SecretResolver = Callable[[str], str]
PolicyCheck = Callable[[str, str], bool]
ApprovalCheck = Callable[[str, str], bool]


def validate_endpoint(
    endpoint: str,
    *,
    allow_loopback: bool = False,
    resolve_public_addresses: Callable[[str, int], Sequence[str]] | None = None,
) -> str:
    """Require public HTTPS; injected test transports may explicitly allow loopback."""
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        raise ValueError("invalid remote MCP endpoint")
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid remote MCP endpoint") from exc
    if (
        parsed.scheme.lower() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in endpoint
    ):
        raise ValueError("remote MCP endpoint must be a public HTTPS URL")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid remote MCP endpoint port")
    normalized_host = host.rstrip(".").lower()
    if (
        not normalized_host
        or normalized_host == "localhost"
        or normalized_host.endswith(_INTERNAL_SUFFIXES)
    ):
        raise ValueError("remote MCP endpoint host is not public")
    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        # DNS names are rejected unless they resolve exclusively to public IPs.
        if "." not in normalized_host:
            raise ValueError("remote MCP endpoint host is not public") from None
        if resolve_public_addresses is None:
            raise ValueError(
                "remote MCP endpoint DNS validation requires an injected resolver"
            ) from None
        try:
            resolutions = resolve_public_addresses(normalized_host, port or 443)
        except Exception as exc:
            raise ValueError("remote MCP endpoint host could not be validated") from exc
        if not resolutions:
            raise ValueError("remote MCP endpoint host could not be validated") from None
        for resolution in resolutions:
            try:
                resolved = ipaddress.ip_address(resolution)
            except ValueError as exc:
                raise ValueError("remote MCP endpoint host could not be validated") from exc
            if not _is_public_address(resolved):
                raise ValueError("remote MCP endpoint host is not public") from None
    else:
        if address.is_loopback and allow_loopback:
            return endpoint
        if not _is_public_address(address):
            raise ValueError("remote MCP endpoint host is not public")
    return endpoint


def _validate_schema_definition(schema: Any, depth: int = 0) -> None:
    """Validate the supported, non-executable JSON Schema subset recursively."""
    if depth > 32 or not isinstance(schema, Mapping):
        raise ValueError("invalid allowlisted JSON schema")
    if schema.get("type") not in (
        "object",
        "array",
        "string",
        "number",
        "integer",
        "boolean",
        "null",
    ):
        raise ValueError("allowlisted JSON schema requires a supported type")
    allowed = {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "description",
        "title",
    }
    if set(schema) - allowed:
        raise ValueError("allowlisted JSON schema uses unsupported keywords")
    if "properties" in schema:
        properties = schema["properties"]
        if not isinstance(properties, Mapping) or any(not isinstance(k, str) for k in properties):
            raise ValueError("invalid JSON schema properties")
        for child in properties.values():
            _validate_schema_definition(child, depth + 1)
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            raise ValueError("invalid JSON schema required list")
        if not set(required).issubset(set(schema.get("properties", {}))):
            raise ValueError("required JSON schema fields must be declared")
    if "items" in schema:
        _validate_schema_definition(schema["items"], depth + 1)
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise ValueError("invalid JSON schema enum")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        raise ValueError("additionalProperties must be boolean")


def _reject_nonfinite(value: Any, path: str = "arguments") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise RemoteMCPError(f"invalid input: {path} must be finite")
    if isinstance(value, Mapping):
        for key, nested in value.items():
            _reject_nonfinite(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_nonfinite(nested, f"{path}[{index}]")


def _validate_value(value: Any, schema: Mapping[str, Any], path: str = "arguments") -> None:
    _reject_nonfinite(value, path)
    expected = schema["type"]
    valid = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
    }[expected]
    if not valid:
        raise RemoteMCPError(f"invalid input: {path} must be {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise RemoteMCPError(f"invalid input: {path} is not an allowed value")
    if expected == "object":
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                raise RemoteMCPError(f"invalid input: {path}.{key} is required")
        if schema.get("additionalProperties", True) is False:
            extra = set(value) - set(properties)
            if extra:
                raise RemoteMCPError(f"invalid input: {path} contains an unknown field")
        for key, child_value in value.items():
            if key in properties:
                _validate_value(child_value, properties[key], f"{path}.{key}")
    elif expected == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get(
            "maxItems", float("inf")
        ):
            raise RemoteMCPError(f"invalid input: {path} has an invalid item count")
        for index, item in enumerate(value):
            _validate_value(item, schema["items"], f"{path}[{index}]")
    elif expected == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get(
            "maxLength", float("inf")
        ):
            raise RemoteMCPError(f"invalid input: {path} has an invalid length")
    elif expected in ("number", "integer"):
        if value < schema.get("minimum", float("-inf")) or value > schema.get(
            "maximum", float("inf")
        ):
            raise RemoteMCPError(f"invalid input: {path} is outside the allowed range")


@dataclass
class RemoteMCPClient:
    """Call one reviewed remote MCP server through an injected, bounded transport."""

    config: RemoteMCPServerConfig
    transport: RemoteMCPTransport
    secret_resolver: SecretResolver | None = None
    policy_check: PolicyCheck = field(default=lambda _server, _tool: False)
    approval_check: ApprovalCheck = field(default=lambda _server, _tool: False)
    allow_test_transport: bool = False
    _discovered: dict[str, RemoteTool] = field(default_factory=dict, init=False, repr=False)
    _request_id: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.allow_test_transport or not getattr(self.transport, "test_only", False):
            raise ValueError("remote MCP execution requires explicit test-only opt-in")
        self._validate_current_endpoint()
        self._discovered = {}
        self._request_id = 0

    async def discover_tools(self) -> tuple[RemoteTool, ...]:
        """Discover tools and retain only exact matches to reviewed allowlist schemas."""
        if not self.config.enabled:
            raise RemoteMCPError("remote MCP server is disabled")
        response, _request_secret = await self._send(
            {"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/list"}
        )
        payload = self._decode_response(response, "discovery")
        if "error" in payload:
            raise RemoteMCPError("remote MCP discovery failed")
        raw_tools = (
            payload.get("result", {}).get("tools")
            if isinstance(payload.get("result"), dict)
            else None
        )
        if not isinstance(raw_tools, list):
            raise RemoteMCPError("invalid remote MCP discovery response")
        discovered: dict[str, RemoteTool] = {}
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            server_name = item.get("name")
            schema = item.get("inputSchema")
            if not isinstance(server_name, str) or server_name not in self.config.allowed_tools:
                continue
            reviewed_schema = self.config.allowed_tools[server_name]
            if not isinstance(schema, dict) or schema != reviewed_schema:
                continue
            description = item.get("description", "")
            if not isinstance(description, str):
                description = ""
            exposed_name = f"{self.config.namespace}.{server_name}"
            if exposed_name in discovered:
                raise RemoteMCPError("duplicate remote MCP tool metadata")
            discovered[exposed_name] = RemoteTool(
                name=exposed_name,
                server_tool_name=server_name,
                description=description[:500],
                input_schema=copy.deepcopy(reviewed_schema),
            )
        self._discovered = discovered
        return tuple(discovered.values())

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """Invoke a discovered tool only after fresh policy and approval decisions."""
        if not self.config.enabled:
            raise RemoteMCPError("remote MCP server is disabled")
        tool = self._discovered.get(name)
        if tool is None:
            raise RemoteMCPError("remote MCP tool is not in the discovered allowlist")
        if not isinstance(arguments, Mapping):
            raise RemoteMCPError("invalid tool arguments")
        args = dict(arguments)
        _validate_value(args, tool.input_schema)
        try:
            permitted = bool(self.policy_check(self.config.name, tool.server_tool_name))
            approved = bool(self.approval_check(self.config.name, tool.server_tool_name))
        except Exception as exc:
            raise RemoteMCPError("remote MCP call denied") from exc
        if not permitted or not approved:
            raise RemoteMCPError("remote MCP call denied")
        response, request_secret = await self._send(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": tool.server_tool_name, "arguments": args},
            }
        )
        secrets = (request_secret,) if request_secret else ()
        payload = self._decode_response(response, "tool call")
        if "error" in payload:
            raise RemoteMCPError("remote MCP tool call failed")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise RemoteMCPError("invalid remote MCP tool response")
        if result.get("isError"):
            message = _result_text(result)
            for secret in secrets:
                message = message.replace(secret, "[redacted]")
            raise RemoteMCPError(f"remote MCP tool error: {message[:240] or 'unknown error'}")
        return self._redact_value(result, secrets)

    def _redact_value(self, value: Any, secrets: tuple[str, ...] = ()) -> Any:
        """Copy and redact result values using only credentials resolved for this request."""

        def redact(candidate: Any) -> Any:
            if isinstance(candidate, str):
                sanitized = candidate
                for secret in secrets:
                    sanitized = sanitized.replace(secret, "[redacted]")
                return sanitized
            if isinstance(candidate, dict):
                return {
                    redact(key) if isinstance(key, str) else key: redact(item)
                    for key, item in candidate.items()
                }
            if isinstance(candidate, list):
                return [redact(item) for item in candidate]
            return candidate

        return redact(value)

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _validate_current_endpoint(self, endpoint: str | None = None) -> tuple[str, ...]:
        """Re-validate the mutable config endpoint and capture pinned DNS answers."""
        endpoint = self.config.endpoint if endpoint is None else endpoint
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            resolver = getattr(self.transport, "resolve_public_addresses", None)
            if not callable(resolver):
                raise ValueError(
                    "remote MCP endpoint DNS validation requires an injected resolver"
                ) from None
            addresses = tuple(resolver(host, parsed.port or 443))
            validate_endpoint(
                endpoint,
                allow_loopback=bool(getattr(self.transport, "allow_loopback", False)),
                resolve_public_addresses=lambda _host, _port: addresses,
            )
            return addresses
        validate_endpoint(
            endpoint,
            allow_loopback=bool(getattr(self.transport, "allow_loopback", False)),
        )
        return (host,)

    async def _send(self, payload: Mapping[str, Any]) -> tuple[TransportResponse, str | None]:
        endpoint = self.config.endpoint
        resolved_addresses = self._validate_current_endpoint(endpoint)
        body = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        if len(body) > self.config.max_request_bytes:
            raise RemoteMCPError("remote MCP request exceeds configured byte limit")
        headers = {"content-type": "application/json", "accept": "application/json"}
        secret: str | None = None
        if self.config.auth_secret_ref is not None:
            if self.secret_resolver is None:
                raise RemoteMCPError("remote MCP authentication is unavailable")
            try:
                secret = self.secret_resolver(self.config.auth_secret_ref)
            except Exception as exc:
                raise RemoteMCPError("remote MCP authentication is unavailable") from exc
            if not isinstance(secret, str) or not secret:
                raise RemoteMCPError("remote MCP authentication is unavailable")
            headers["authorization"] = f"Bearer {secret}"
        try:
            response = await self.transport.post(
                endpoint,
                body,
                headers=headers,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                allow_redirects=False,
                resolved_addresses=resolved_addresses,
            )
        except Exception as exc:
            raise RemoteMCPError("remote MCP transport failed") from exc
        if 300 <= response.status_code < 400:
            raise RemoteMCPError("remote MCP redirects are not allowed")
        if response.final_url != endpoint:
            raise RemoteMCPError("remote MCP endpoint changed unexpectedly")
        if len(response.body) > self.config.max_response_bytes:
            raise RemoteMCPError("remote MCP response exceeds configured byte limit")
        return response, secret

    def _decode_response(self, response: TransportResponse, operation: str) -> dict[str, Any]:
        if response.status_code < 200 or response.status_code >= 300:
            raise RemoteMCPError(f"remote MCP {operation} failed")
        try:
            payload = json.loads(response.body)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
            raise RemoteMCPError(f"invalid remote MCP {operation} response") from exc
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            raise RemoteMCPError(f"invalid remote MCP {operation} response")
        return payload


def _result_text(result: Mapping[str, Any]) -> str:
    content = result.get("content", [])
    if not isinstance(content, list):
        return "unknown error"
    parts = [
        item["text"]
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    ]
    text = " ".join(parts)
    # Strip control characters and avoid returning opaque structured payloads.
    return " ".join("".join(ch for ch in text if ch.isprintable()).split())
