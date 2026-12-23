from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from core.tools.integration_registry import (
    HttpxTransport,
    IntegrationError,
    IntegrationLimits,
    IntegrationRecord,
    IntegrationRegistry,
    OperationSpec,
    TransportResponse,
    validate_json_schema,
)

OWNER_ID = "owner-123"
SECRET_VALUE = "test-secret-value"
PUBLIC_IP = "93.184.216.34"
BASE_URL = "https://api.example.com"


class MemoryStore:
    def __init__(self) -> None:
        self.records: dict[str, IntegrationRecord] = {}
        self.requests: dict[str, int] = {}

    async def add(self, record: IntegrationRecord) -> IntegrationRecord:
        self.records[record.id] = record
        return record

    async def get(self, integration_id: str) -> IntegrationRecord | None:
        return self.records.get(integration_id)

    async def list(self) -> Sequence[IntegrationRecord]:
        return tuple(self.records.values())

    async def update(self, record: IntegrationRecord) -> IntegrationRecord:
        self.records[record.id] = record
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
        del window_seconds
        record = self.records.get(integration_id)
        if record is None or record.owner_id != owner_id:
            return False
        if record.status != "active":
            return False
        if (
            record.config_hash != expected_config_hash
            or record.approved_hash != expected_config_hash
        ):
            return False
        count = self.requests.get(integration_id, 0)
        if count >= max_requests:
            return False
        self.requests[integration_id] = count + 1
        return True


class FakeDns:
    def __init__(self, addresses: Sequence[str] = (PUBLIC_IP,)) -> None:
        self.addresses = addresses
        self.lookups: list[tuple[str, int]] = []

    async def resolve(self, host: str, port: int) -> Sequence[str]:
        self.lookups.append((host, port))
        return self.addresses


class FakeSecrets:
    async def resolve(self, secret_ref: str) -> str:
        assert secret_ref == "secret://test/service"
        return SECRET_VALUE


class FakeTransport:
    test_only = True

    def __init__(self, response: TransportResponse | None = None) -> None:
        self.response = response or TransportResponse(
            status_code=200,
            headers={"content-type": "application/json; charset=utf-8"},
            body=b'{"id":"item-7","api_key":"private-key","note":"test-secret-value"}',
            final_url=f"{BASE_URL}/v1/items/item-7",
        )
        self.calls: list[dict[str, Any]] = []

    async def request(
        self,
        *,
        method: str,
        url: str,
        resolved_addresses: tuple[str, ...],
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: float,
        max_response_bytes: int,
        follow_redirects: bool,
    ) -> TransportResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "resolved_addresses": resolved_addresses,
                "headers": headers,
                "follow_redirects": follow_redirects,
                "body": body,
                "timeout_seconds": timeout_seconds,
                "max_response_bytes": max_response_bytes,
            }
        )
        return self.response


class FakeApproval:
    async def __call__(
        self, *, owner_id: str, integration_id: str, config_hash: str, approval_token: str
    ) -> bool:
        return (
            owner_id == OWNER_ID
            and integration_id == "inventory"
            and len(config_hash) == 64
            and approval_token == "owner-approved"
        )


def _spec() -> OperationSpec:
    return OperationSpec(
        operation_id="getItem",
        method="GET",
        path_template="/v1/items/{item_id}",
        parameters_schema={
            "type": "object",
            "properties": {"item_id": {"type": "string", "minLength": 1, "maxLength": 40}},
            "required": ["item_id"],
            "additionalProperties": False,
        },
        reviewed_snippet='{"operationId":"getItem","method":"GET","path":"/v1/items/{item_id}"}',
    )


def _record(
    *,
    base_url: str = BASE_URL,
    secret_ref: str | None = "secret://test/service",
    status: str = "inactive",
    operations: tuple[OperationSpec, ...] | None = None,
    limits: IntegrationLimits | None = None,
) -> IntegrationRecord:
    return IntegrationRecord(
        id="inventory",
        name="Inventory",
        owner_id=OWNER_ID,
        base_url=base_url,
        secret_ref=secret_ref,
        operations=operations or (_spec(),),
        limits=limits or IntegrationLimits(),
        status=status,  # type: ignore[arg-type]
    )


def _registry(
    *,
    store: MemoryStore | None = None,
    transport: FakeTransport | None = None,
    dns: FakeDns | None = None,
    loopback_test_hosts: frozenset[str] = frozenset(),
) -> tuple[IntegrationRegistry, MemoryStore, FakeTransport, FakeDns]:
    actual_store = store or MemoryStore()
    actual_transport = transport or FakeTransport()
    actual_dns = dns or FakeDns()
    registry = IntegrationRegistry(
        actual_store,
        transport=actual_transport,
        approval_verifier=FakeApproval(),
        secret_resolver=FakeSecrets(),
        dns_resolver=actual_dns,
        loopback_test_hosts=loopback_test_hosts,
        allow_test_transport=True,
    )
    return registry, actual_store, actual_transport, actual_dns


async def _active_registry(
    *,
    transport: FakeTransport | None = None,
    dns: FakeDns | None = None,
) -> tuple[IntegrationRegistry, MemoryStore, FakeTransport, FakeDns]:
    registry, store, actual_transport, actual_dns = _registry(transport=transport, dns=dns)
    await registry.register(_record())
    proposal = await registry.propose_approval("inventory", owner_id=OWNER_ID)
    await registry.approve(proposal, owner_id=OWNER_ID, approval_token="owner-approved")
    return registry, store, actual_transport, actual_dns


@pytest.mark.parametrize(
    "schema,value",
    [
        (
            {
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 5}},
                "required": ["count"],
                "additionalProperties": False,
            },
            {"count": 3},
        ),
        ({"type": "array", "items": {"type": "string"}, "minItems": 1}, ["ok"]),
        ({"type": "boolean", "enum": [True]}, True),
    ],
)
def test_json_schema_subset_accepts_supported_valid_values(
    schema: dict[str, Any], value: Any
) -> None:
    validate_json_schema(value, schema)


def test_json_schema_rejects_unsupported_keywords_and_bad_values() -> None:
    with pytest.raises(IntegrationError, match="invalid_schema"):
        validate_json_schema("x", {"type": "string", "pattern": "x"})
    with pytest.raises(IntegrationError, match="invalid_arguments"):
        validate_json_schema(
            {"unexpected": 1}, {"type": "object", "properties": {}, "additionalProperties": False}
        )


@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.example.com",
        "https://user:pass@example.com",
        "https://localhost",
        "https://service.internal",
        "https://127.0.0.1",
        "https://10.2.3.4",
        "https://169.254.169.254",
        "https://[ff02::1]",
    ],
)
async def test_register_denies_unsafe_endpoint_targets(base_url: str) -> None:
    registry, _, _, _ = _registry()
    with pytest.raises(IntegrationError):
        await registry.register(_record(base_url=base_url))


async def test_loopback_test_fixture_requires_explicit_allowlist_and_loopback_dns() -> None:
    registry, _, _, _ = _registry(
        dns=FakeDns(("127.0.0.1",)),
        loopback_test_hosts=frozenset({"127.0.0.1"}),
    )
    await registry.register(_record(base_url="http://127.0.0.1:8765"))

    denied, _, _, _ = _registry(dns=FakeDns(("127.0.0.1",)))
    await denied.register(_record())
    proposal = await denied.propose_approval("inventory", owner_id=OWNER_ID)
    await denied.approve(proposal, owner_id=OWNER_ID, approval_token="owner-approved")
    with pytest.raises(IntegrationError, match="target_denied"):
        await denied.execute("inventory", "getItem", {"item_id": "x"}, owner_id=OWNER_ID)


async def test_unapproved_integration_cannot_execute() -> None:
    registry, _, transport, _ = _registry()
    await registry.register(_record())
    with pytest.raises(IntegrationError, match="not_approved"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert transport.calls == []


async def test_live_transport_is_rejected_and_kept_network_disabled() -> None:
    with pytest.raises(IntegrationError, match="network_disabled"):
        IntegrationRegistry(
            MemoryStore(),
            transport=HttpxTransport(),
            approval_verifier=FakeApproval(),
            secret_resolver=FakeSecrets(),
            dns_resolver=FakeDns(),
            allow_test_transport=True,
        )
    transport = HttpxTransport()
    with pytest.raises(IntegrationError, match="network_disabled"):
        await transport.request(
            method="GET",
            url=BASE_URL,
            resolved_addresses=(PUBLIC_IP,),
            headers={},
            body=b"",
            timeout_seconds=1,
            max_response_bytes=128,
            follow_redirects=False,
        )


async def test_only_selected_operation_executes_with_safe_limits_and_url_template() -> None:
    registry, _, transport, _ = await _active_registry()
    with pytest.raises(IntegrationError, match="operation_denied"):
        await registry.execute("inventory", "deleteAll", {}, owner_id=OWNER_ID)
    assert transport.calls == []

    await registry.execute("inventory", "getItem", {"item_id": "item/7"}, owner_id=OWNER_ID)
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"] == f"{BASE_URL}/v1/items/item%2F7"
    assert transport.calls[0]["resolved_addresses"] == (PUBLIC_IP,)
    assert transport.calls[0]["follow_redirects"] is False
    assert transport.calls[0]["headers"]["authorization"] == f"Bearer {SECRET_VALUE}"


async def test_dns_resolution_rejects_any_non_public_answer() -> None:
    registry, _, transport, _ = await _active_registry(dns=FakeDns((PUBLIC_IP, "192.168.1.1")))
    with pytest.raises(IntegrationError, match="target_denied"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert transport.calls == []


async def test_redirect_is_denied_before_any_redirect_request_or_auth_forwarding() -> None:
    redirect = TransportResponse(
        status_code=302,
        headers={"location": "http://127.0.0.1/admin"},
        body=b"{}",
        final_url=f"{BASE_URL}/v1/items/item-7",
        redirected=True,
    )
    registry, _, transport, _ = await _active_registry(transport=FakeTransport(redirect))
    with pytest.raises(IntegrationError, match="redirect_denied"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert len(transport.calls) == 1
    assert transport.calls[0]["follow_redirects"] is False
    assert SECRET_VALUE not in repr(redirect.headers)


async def test_final_url_rejects_private_target_and_origin_change() -> None:
    private = TransportResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body=b"{}",
        final_url="https://10.0.0.1/steal",
    )
    registry, _, _, _ = await _active_registry(transport=FakeTransport(private))
    with pytest.raises(IntegrationError, match="redirect_denied"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)

    changed_origin = replace(private, final_url="https://other.example.org/steal")
    registry, _, _, _ = await _active_registry(transport=FakeTransport(changed_origin))
    with pytest.raises(IntegrationError, match="redirect_denied"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)


async def test_final_url_origin_comparison_normalizes_host_and_effective_port() -> None:
    allowed_variation = TransportResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body=b"{}",
        final_url="HTTPS://API.EXAMPLE.COM.:443/v1/items/item-7",
    )
    registry, _, _, _ = await _active_registry(transport=FakeTransport(allowed_variation))
    result = await registry.execute(
        "inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID
    )
    assert result["status"] == 200

    wrong_port = replace(allowed_variation, final_url="https://api.example.com:444/v1/items/item-7")
    registry, _, _, _ = await _active_registry(transport=FakeTransport(wrong_port))
    with pytest.raises(IntegrationError, match="redirect_denied"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)


async def test_response_size_limit_is_enforced_even_by_injected_transport() -> None:
    response = TransportResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body=json.dumps({"large": "x" * 300}).encode(),
        final_url=f"{BASE_URL}/v1/items/item-7",
    )
    limits = IntegrationLimits(max_response_bytes=128)
    registry, _, _, _ = _registry(transport=FakeTransport(response))
    await registry.register(_record(limits=limits))
    proposal = await registry.propose_approval("inventory", owner_id=OWNER_ID)
    await registry.approve(proposal, owner_id=OWNER_ID, approval_token="owner-approved")
    with pytest.raises(IntegrationError, match="response_too_large"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)


async def test_response_output_redacts_sensitive_fields_and_raw_secret_bytes() -> None:
    body = json.dumps(
        {"id": "item-7", "api_key": "anything", "note": f"echo {SECRET_VALUE}"}
    ).encode()
    response = TransportResponse(
        status_code=200,
        headers={"content-type": "application/json"},
        body=body,
        final_url=f"{BASE_URL}/v1/items/item-7",
    )
    registry, _, _, _ = await _active_registry(transport=FakeTransport(response))
    result = await registry.execute(
        "inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID
    )
    assert result["data"] == {
        "id": "item-7",
        "api_key": "[REDACTED]",
        "note": "echo [REDACTED]",
    }
    assert SECRET_VALUE not in repr(result)


async def test_error_does_not_include_transport_exception_details() -> None:
    class FailingTransport(FakeTransport):
        async def request(self, **kwargs: Any) -> TransportResponse:
            del kwargs
            raise RuntimeError(f"leaked {SECRET_VALUE}")

    registry, _, _, _ = await _active_registry(transport=FailingTransport())
    with pytest.raises(IntegrationError) as error:
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert error.value.code == "transport_error"
    assert SECRET_VALUE not in str(error.value)


async def test_approval_is_bound_to_config_hash_and_owner() -> None:
    registry, store, _, _ = _registry()
    await registry.register(_record())
    proposal = await registry.propose_approval("inventory", owner_id=OWNER_ID)
    with pytest.raises(IntegrationError, match="not_found"):
        await registry.propose_approval("inventory", owner_id="other-owner")
    altered = replace(store.records["inventory"], name="Changed")
    await store.update(altered)
    with pytest.raises(IntegrationError, match="stale_config"):
        await registry.approve(proposal, owner_id=OWNER_ID, approval_token="owner-approved")


async def test_disable_or_revoke_prevents_execution() -> None:
    registry, _, transport, _ = await _active_registry()
    await registry.disable("inventory", owner_id=OWNER_ID)
    with pytest.raises(IntegrationError, match="not_approved"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert transport.calls == []

    registry, _, transport, _ = await _active_registry()
    await registry.revoke("inventory", owner_id=OWNER_ID)
    with pytest.raises(IntegrationError, match="not_approved"):
        await registry.execute("inventory", "getItem", {"item_id": "item-7"}, owner_id=OWNER_ID)
    assert transport.calls == []
