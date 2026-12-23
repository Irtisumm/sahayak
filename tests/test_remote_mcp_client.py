"""Hermetic tests for the opt-in remote MCP client boundary."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from core.mcp_client import (
    RemoteMCPClient,
    RemoteMCPError,
    RemoteMCPServerConfig,
    RemoteTool,
    TransportResponse,
    validate_endpoint,
)

ENDPOINT = "https://mcp.example.org/rpc"
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "count": {"type": "integer", "minimum": 1, "maximum": 5},
        "ratio": {"type": "number"},
    },
    "required": ["query"],
    "additionalProperties": False,
}


class FakeTransport:
    test_only = True
    allow_loopback = False

    def __init__(self, responses: list[bytes | dict[str, Any] | TransportResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []
        self.resolutions: list[list[str]] = []
        self.resolved_ips = ["93.184.216.34"]

    def resolve_public_addresses(self, host: str, port: int) -> list[str]:
        self.resolutions.append([host, str(port)])
        return list(self.resolved_ips)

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
    ) -> TransportResponse:
        self.calls.append(
            {
                "endpoint": endpoint,
                "body": body,
                "headers": dict(headers),
                "timeout_seconds": timeout_seconds,
                "max_response_bytes": max_response_bytes,
                "allow_redirects": allow_redirects,
                "resolved_addresses": resolved_addresses,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, TransportResponse):
            return response
        raw = response if isinstance(response, bytes) else json.dumps(response).encode()
        return TransportResponse(200, raw, endpoint)


def _rpc_result(result: Any, request_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _client(
    config: RemoteMCPServerConfig, transport: FakeTransport, **kwargs: Any
) -> RemoteMCPClient:
    return RemoteMCPClient(config, transport, allow_test_transport=True, **kwargs)


def _config(**overrides: Any) -> RemoteMCPServerConfig:
    values: dict[str, Any] = {
        "name": "reviewed-server",
        "endpoint": ENDPOINT,
        "namespace": "reviewed",
        "allowed_tools": {"search": TOOL_SCHEMA},
        "enabled": True,
    }
    values.update(overrides)
    return RemoteMCPServerConfig(**values)


@pytest.mark.asyncio
async def test_discovery_only_exposes_reviewed_names_and_exact_schemas() -> None:
    transport = FakeTransport(
        [
            _rpc_result(
                {
                    "tools": [
                        {
                            "name": "search",
                            "description": "reviewed search",
                            "inputSchema": TOOL_SCHEMA,
                        },
                        {
                            "name": "delete_all",
                            "description": "unreviewed",
                            "inputSchema": TOOL_SCHEMA,
                        },
                        {"name": "search", "inputSchema": {"type": "string"}},
                    ]
                }
            )
        ]
    )
    client = _client(_config(), transport)

    discovered = await client.discover_tools()

    assert len(discovered) == 1
    assert discovered[0].name == "reviewed.search"
    assert discovered[0].server_tool_name == "search"
    assert discovered[0].input_schema == TOOL_SCHEMA
    request = json.loads(transport.calls[0]["body"])
    assert request["method"] == "tools/list"
    assert transport.calls[0]["allow_redirects"] is False
    assert transport.calls[0]["resolved_addresses"] == ("93.184.216.34",)
    assert transport.resolutions


@pytest.mark.asyncio
async def test_disabled_server_is_denied_without_transport_call() -> None:
    transport = FakeTransport([])
    client = _client(_config(enabled=False), transport)

    with pytest.raises(RemoteMCPError, match="disabled"):
        await client.discover_tools()

    assert transport.calls == []


@pytest.mark.asyncio
async def test_call_rechecks_policy_and_approval_and_validates_arguments() -> None:
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            _rpc_result({"content": [{"type": "text", "text": "found"}]}),
        ]
    )
    policy_calls: list[tuple[str, str]] = []
    approval_calls: list[tuple[str, str]] = []

    def policy_check(server: str, tool: str) -> bool:
        policy_calls.append((server, tool))
        return True

    def approval_check(server: str, tool: str) -> bool:
        approval_calls.append((server, tool))
        return True

    client = _client(
        _config(),
        transport,
        policy_check=policy_check,
        approval_check=approval_check,
    )
    await client.discover_tools()

    with pytest.raises(RemoteMCPError, match="required"):
        await client.call_tool("reviewed.search", {"count": 2})
    result = await client.call_tool("reviewed.search", {"query": "weather", "count": 2})

    assert result["content"][0]["text"] == "found"
    assert policy_calls == [("reviewed-server", "search")]
    assert approval_calls == [("reviewed-server", "search")]
    invocation = json.loads(transport.calls[-1]["body"])
    assert invocation["method"] == "tools/call"
    assert invocation["params"]["name"] == "search"


@pytest.mark.asyncio
async def test_successful_result_redacts_secret_in_content_and_structured_content() -> None:
    secret = "token-secret-123"
    response = _rpc_result(
        {
            "content": [{"type": "text", "text": f"received {secret}"}],
            "structuredContent": {"nested": [f"value={secret}", {"value": secret}]},
        }
    )
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            response,
        ]
    )
    config = _config(auth_secret_ref="secret://remote/key")
    client = _client(
        config,
        transport,
        secret_resolver=lambda _ref: secret,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()

    result = await client.call_tool("reviewed.search", {"query": "echo"})

    assert result["content"][0]["text"] == "received [redacted]"
    assert result["structuredContent"] == {"nested": ["value=[redacted]", {"value": "[redacted]"}]}
    assert response["result"]["content"][0]["text"] == f"received {secret}"


@pytest.mark.asyncio
async def test_call_time_server_disable_and_policy_denial_block_call() -> None:
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]})]
    )
    config = _config()
    client = _client(
        config,
        transport,
        policy_check=lambda _server, _tool: False,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()
    with pytest.raises(RemoteMCPError, match="denied"):
        await client.call_tool("reviewed.search", {"query": "x"})
    assert len(transport.calls) == 1

    config.enabled = False
    with pytest.raises(RemoteMCPError, match="disabled"):
        await client.call_tool("reviewed.search", {"query": "x"})
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://mcp.example.org/rpc",
        "https://127.0.0.1/rpc",
        "https://10.0.0.1/rpc",
        "https://169.254.10.20/rpc",
        "https://[::1]/rpc",
        "https://router.local/rpc",
        "https://metadata.internal/rpc",
        "https://service.example.home.arpa/rpc",
        "https://service.corp/rpc",
        "https://service.test/rpc",
        "https://[ff02::1]/rpc",
        "https://[::ffff:127.0.0.1]/rpc",
        "https://user:pass@mcp.example.org/rpc",
        "https://mcp.example.org/rpc?token=x",
    ],
)
def test_endpoint_rejects_nonpublic_or_unsafe_urls(endpoint: str) -> None:
    with pytest.raises(ValueError):
        validate_endpoint(endpoint)


def test_loopback_is_only_accepted_for_explicit_test_transport() -> None:
    class LoopbackTransport(FakeTransport):
        allow_loopback = True

    validate_endpoint("https://127.0.0.1/rpc", allow_loopback=True)
    _client(_config(endpoint="https://127.0.0.1/rpc"), LoopbackTransport([]))
    with pytest.raises(ValueError):
        _client(_config(endpoint="https://127.0.0.1/rpc"), FakeTransport([]))


def test_dns_resolution_must_be_public_and_injected() -> None:
    with pytest.raises(ValueError, match="injected resolver"):
        validate_endpoint("https://mcp.example.org/rpc")
    with pytest.raises(ValueError, match="not public"):
        validate_endpoint(
            "https://mcp.example.org/rpc",
            resolve_public_addresses=lambda _host, _port: ["127.0.0.1"],
        )
    assert (
        validate_endpoint(
            "https://mcp.example.org/rpc",
            resolve_public_addresses=lambda _host, _port: ["93.184.216.34"],
        )
        == "https://mcp.example.org/rpc"
    )


@pytest.mark.asyncio
async def test_successful_result_redacts_secret_from_content_and_structured_content() -> None:
    secret = "bearer-secret-value"
    echoed = _rpc_result(
        {
            "content": [{"type": "text", "text": f"token={secret}"}],
            "structuredContent": {"nested": [f"{secret}-suffix", {"value": secret}]},
        }
    )
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            echoed,
        ]
    )
    config = _config(auth_secret_ref="secret://mcp/token")
    client = _client(
        config,
        transport,
        secret_resolver=lambda _ref: secret,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()

    result = await client.call_tool("reviewed.search", {"query": "x"})

    assert result["content"][0]["text"] == "token=[redacted]"
    assert result["structuredContent"]["nested"] == ["[redacted]-suffix", {"value": "[redacted]"}]
    assert secret not in json.dumps(result)
    assert echoed["result"]["content"][0]["text"] == f"token={secret}"


@pytest.mark.asyncio
async def test_mutated_endpoint_is_revalidated_before_each_request() -> None:
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]})]
    )
    config = _config()
    client = _client(config, transport)
    config.endpoint = "https://10.0.0.2/rpc"

    with pytest.raises(ValueError, match="not public"):
        await client.discover_tools()

    assert transport.calls == []


@pytest.mark.asyncio
async def test_dns_rebinding_to_private_address_fails_closed() -> None:
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]})]
    )
    config = _config(endpoint="https://mcp.example.org/rpc")
    client = _client(config, transport)
    assert transport.resolutions
    transport.resolved_ips = ["10.0.0.3"]

    with pytest.raises(ValueError, match="not public"):
        await client.discover_tools()

    assert transport.calls == []


@pytest.mark.asyncio
async def test_nonfinite_numeric_argument_is_rejected_before_request() -> None:
    numeric_schema = {
        "type": "object",
        "properties": {"value": {"type": "number"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "measure", "inputSchema": numeric_schema}]})]
    )
    config = _config(allowed_tools={"measure": numeric_schema})
    client = _client(
        config,
        transport,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()

    with pytest.raises(RemoteMCPError, match="finite"):
        await client.call_tool("reviewed.measure", {"value": float("nan")})

    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_response_overflow_is_rejected() -> None:
    transport = FakeTransport([b"x" * 129])
    client = _client(_config(max_response_bytes=128), transport)

    with pytest.raises(RemoteMCPError, match="byte limit"):
        await client.discover_tools()


@pytest.mark.asyncio
async def test_remote_tool_error_redacts_auth_secret_and_never_leaks_exception() -> None:
    secret = "private-secret-value"
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            _rpc_result(
                {"isError": True, "content": [{"type": "text", "text": f"failed using {secret}"}]}
            ),
        ]
    )
    config = _config(auth_secret_ref="secret://mcp/auth")
    client = _client(
        config,
        transport,
        secret_resolver=lambda ref: secret if ref == config.auth_secret_ref else "",
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()

    with pytest.raises(RemoteMCPError) as error:
        await client.call_tool("reviewed.search", {"query": "x"})

    assert secret not in str(error.value)
    assert "[redacted]" in str(error.value)
    assert secret not in repr(config)
    assert transport.calls[-1]["headers"]["authorization"] == f"Bearer {secret}"
    assert transport.calls[-1]["allow_redirects"] is False


@pytest.mark.asyncio
async def test_auth_resolver_transient_failure_denies_without_tool_request() -> None:
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]})]
    )
    config = _config(auth_secret_ref="secret://auth-token")

    def fail_resolution(_ref: str) -> str:
        raise RuntimeError("secret store temporarily unavailable")

    client = _client(
        config,
        transport,
        secret_resolver=fail_resolution,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    config.auth_secret_ref = None
    await client.discover_tools()
    config.auth_secret_ref = "secret://auth-token"

    with pytest.raises(RemoteMCPError, match="authentication is unavailable") as error:
        await client.call_tool("reviewed.search", {"query": "safe"})

    assert "temporarily unavailable" not in str(error.value)
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_tool_result_uses_cached_request_secret_without_resolving_again() -> None:
    secret = "transient-safe-bearer"
    transport = FakeTransport(
        [
            _rpc_result(
                {
                    "content": [{"type": "text", "text": f"echo {secret}"}],
                    "structuredContent": {"echo": secret},
                }
            ),
        ]
    )
    config = _config(auth_secret_ref="secret://auth-token")
    resolver_calls = 0

    def resolver(_ref: str) -> str:
        nonlocal resolver_calls
        resolver_calls += 1
        if resolver_calls > 1:
            raise RuntimeError("transient resolver failure")
        return secret

    client = _client(
        config,
        transport,
        secret_resolver=resolver,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    client._discovered["reviewed.search"] = RemoteTool(
        name="reviewed.search",
        server_tool_name="search",
        description="reviewed",
        input_schema=TOOL_SCHEMA,
    )

    result = await client.call_tool("reviewed.search", {"query": "safe"})

    assert resolver_calls == 1
    assert result["content"][0]["text"] == "echo [redacted]"
    assert result["structuredContent"]["echo"] == "[redacted]"
    assert secret not in json.dumps(result)


@pytest.mark.asyncio
async def test_auth_uses_secret_reference_and_redacts_success_result() -> None:
    secret = "private-auth-value"
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            _rpc_result(
                {
                    "content": [{"type": "text", "text": f"echo {secret}"}],
                    "structuredContent": {"nested": [f"value {secret}"]},
                }
            ),
        ]
    )
    config = _config(auth_secret_ref="secret://mcp/auth")
    client = _client(
        config,
        transport,
        secret_resolver=lambda _ref: secret,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )

    await client.discover_tools()
    result = await client.call_tool("reviewed.search", {"query": "safe"})

    assert config.auth_secret_ref == "secret://mcp/auth"
    assert secret not in repr(config)
    assert secret not in vars(config).values()
    assert transport.calls[0]["headers"]["authorization"] == f"Bearer {secret}"
    assert result["content"][0]["text"] == "echo [redacted]"
    assert result["structuredContent"]["nested"][0] == "value [redacted]"
    assert secret not in repr(result)


@pytest.mark.asyncio
async def test_unknown_tool_and_missing_approval_are_denied() -> None:
    transport = FakeTransport(
        [_rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]})]
    )
    client = _client(
        _config(),
        transport,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: False,
    )
    await client.discover_tools()
    with pytest.raises(RemoteMCPError, match="not in the discovered allowlist"):
        await client.call_tool("reviewed.unknown", {"query": "x"})
    with pytest.raises(RemoteMCPError, match="denied"):
        await client.call_tool("reviewed.search", {"query": "x"})
    assert len(transport.calls) == 1


def test_reviewed_schema_rejects_unsupported_keywords_and_invalid_shape() -> None:
    with pytest.raises(ValueError, match="unsupported keywords"):
        _config(allowed_tools={"search": {"type": "object", "$ref": "https://schema.example"}})
    with pytest.raises(ValueError, match="required"):
        _config(
            allowed_tools={
                "search": {
                    "type": "object",
                    "properties": {},
                    "required": ["missing"],
                }
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
async def test_transient_secret_resolver_failure_cannot_bypass_result_redaction(
    is_error: bool,
) -> None:
    secret = "transient-auth-secret"
    calls = 0

    def resolve_secret(_ref: str) -> str:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError("transient vault failure")
        return secret

    result: dict[str, Any] = {
        "content": [{"type": "text", "text": f"echo {secret}"}],
        "structuredContent": {"nested": [secret]},
    }
    if is_error:
        result["isError"] = True
    transport = FakeTransport(
        [
            _rpc_result({"tools": [{"name": "search", "inputSchema": TOOL_SCHEMA}]}),
            _rpc_result(result),
        ]
    )
    config = _config(auth_secret_ref="secret://reviewed/auth")
    client = _client(
        config,
        transport,
        secret_resolver=resolve_secret,
        policy_check=lambda _server, _tool: True,
        approval_check=lambda _server, _tool: True,
    )
    await client.discover_tools()

    if is_error:
        with pytest.raises(RemoteMCPError) as error:
            await client.call_tool("reviewed.search", {"query": "x"})
        assert secret not in str(error.value)
        assert "[redacted]" in str(error.value)
    else:
        safe_result = await client.call_tool("reviewed.search", {"query": "x"})
        assert secret not in repr(safe_result)
        assert safe_result["content"][0]["text"] == "echo [redacted]"
        assert safe_result["structuredContent"]["nested"] == ["[redacted]"]

    assert calls == 2
    assert len(transport.calls) == 2
