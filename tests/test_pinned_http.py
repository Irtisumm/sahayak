"""Deterministic tests for the pinned HTTPS transport factory."""

from __future__ import annotations

import ipaddress
import ssl
from collections.abc import Sequence
from typing import Any

import httpcore
import pytest

from core.security.pinned_http import (
    RedirectNotAllowedError,
    ResponseTooLargeError,
    UnsafeTargetError,
    UnsupportedContentEncodingError,
    create_pinned_async_client,
    validate_hostname_port,
    validate_public_addresses,
)


class FakeResolver:
    def __init__(self, answers: dict[str, Sequence[str]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    async def resolve(self, host: str, port: int) -> Sequence[str]:
        self.calls.append((host, port))
        return self.answers[host]


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False
        self.tls_hostname: str | None = None
        self.tls_context: ssl.SSLContext | None = None

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        if not self.chunks:
            return b""
        return self.chunks.pop(0)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        return None

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        self.tls_hostname = server_hostname
        self.tls_context = ssl_context
        return self

    async def aclose(self) -> None:
        self.closed = True

    def get_extra_info(self, info: str) -> Any:
        return None


class FakeBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.connected_hosts: list[str] = []
        self.streams: list[FakeStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected_hosts.append(host)
        stream = FakeStream(self.chunks)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not supported")

    async def sleep(self, seconds: float) -> None:
        return None


def test_validate_public_addresses_rejects_private_and_metadata() -> None:
    assert validate_public_addresses(["93.184.216.34"]) == (ipaddress.ip_address("93.184.216.34"),)
    for address in (
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "172.16.0.1",
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "168.63.129.16",
        "::1",
        "fe80::1",
        "fc00::1",
        "0.0.0.0",
        "224.0.0.1",
        "64:ff9b::7f00:1",
        "93.184.216.34",
    ):
        if address == "93.184.216.34":
            continue
        with pytest.raises(UnsafeTargetError):
            validate_public_addresses([address])
    with pytest.raises(UnsafeTargetError):
        validate_public_addresses(["93.184.216.34", "127.0.0.1"])


@pytest.mark.parametrize(
    ("hostname", "port"),
    [
        ("localhost", 443),
        ("service.internal", 443),
        ("bad host.example", 443),
        ("example.com", 0),
        ("example.com", True),
    ],
)
def test_hostname_and_port_validation_rejects_unsafe_values(hostname: str, port: int) -> None:
    with pytest.raises(UnsafeTargetError):
        validate_hostname_port(hostname, port)


def test_client_factory_rejects_unbounded_or_invalid_limits() -> None:
    import httpx

    with pytest.raises(ValueError, match="max_response_bytes"):
        create_pinned_async_client(max_response_bytes=0)
    with pytest.raises(ValueError, match="max_connections"):
        create_pinned_async_client(max_connections=True)
    with pytest.raises(ValueError, match="all timeout phases"):
        create_pinned_async_client(timeout=httpx.Timeout(None))
    with pytest.raises(ValueError, match="finite positive"):
        create_pinned_async_client(timeout=httpx.Timeout(float("inf")))


async def test_resolver_change_is_revalidated_for_each_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = FakeResolver({"example.com": ["93.184.216.34"]})
    client = create_pinned_async_client(resolver=resolver)
    assert client.follow_redirects is False
    assert client.timeout.connect == 5.0
    assert client.timeout.read == 10.0
    assert client.timeout.write == 10.0
    assert client.timeout.pool == 5.0

    class GoodPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
            return httpcore.Response(status=200, headers=[], content=b"ok")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", GoodPool)
    try:
        assert (await client.get("https://example.com/")).content == b"ok"
        resolver.answers["example.com"] = ["127.0.0.1"]
        with pytest.raises(UnsafeTargetError):
            await client.get("https://example.com/")
    finally:
        await client.aclose()
    assert resolver.calls == [("example.com", 443), ("example.com", 443)]


async def test_pinned_backend_connects_to_validated_ip_only() -> None:
    backend = FakeBackend([b"ok"])
    from core.security.pinned_http import _PinnedNetworkBackend

    pinned = _PinnedNetworkBackend(
        hostname="example.com",
        port=443,
        addresses=(ipaddress.ip_address("93.184.216.34"),),
        backend=backend,
    )
    stream = await pinned.connect_tcp("example.com", 443)
    assert backend.connected_hosts == ["93.184.216.34"]
    assert await stream.read(2) == b"ok"
    await stream.aclose()


async def test_factory_request_pins_ip_and_uses_original_tls_hostname() -> None:
    resolver = FakeResolver({"example.com": ["93.184.216.34"]})
    backend = FakeBackend([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"])
    client = create_pinned_async_client(resolver=resolver, network_backend=backend)
    try:
        response = await client.get("https://example.com/")
        assert response.content == b"ok"
        assert backend.connected_hosts == ["93.184.216.34"]
        assert len(backend.streams) == 1
        assert backend.streams[0].tls_hostname == "example.com"
        assert backend.streams[0].tls_context is not None
        assert backend.streams[0].tls_context.verify_mode == ssl.CERT_REQUIRED
        assert backend.streams[0].tls_context.check_hostname is True
    finally:
        await client.aclose()


async def test_tls_uses_original_hostname_and_verifying_context() -> None:
    backend = FakeBackend([b"ok"])
    from core.security.pinned_http import _PinnedNetworkBackend

    pinned = _PinnedNetworkBackend(
        hostname="example.com",
        port=443,
        addresses=(ipaddress.ip_address("93.184.216.34"),),
        backend=backend,
    )
    stream = await pinned.connect_tcp("example.com", 443)
    assert isinstance(stream, FakeStream)
    tls_stream = await stream.start_tls(
        ssl_context=ssl.create_default_context(),
        server_hostname="example.com",
    )
    assert tls_stream is stream
    assert stream.tls_hostname == "example.com"
    assert stream.tls_context is not None
    assert stream.tls_context.verify_mode == ssl.CERT_REQUIRED
    assert stream.tls_context.check_hostname is True
    await stream.aclose()


async def test_rejects_insecure_urls_before_resolution() -> None:
    resolver = FakeResolver({})
    client = create_pinned_async_client(resolver=resolver)
    try:
        for url in (
            "http://example.com/",
            "https://user:password@example.com/",
            "https://example.com/path#fragment",
        ):
            with pytest.raises(UnsafeTargetError):
                await client.get(url)
    finally:
        await client.aclose()
    assert resolver.calls == []


async def test_compressed_response_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = FakeResolver({"example.com": ["93.184.216.34"]})
    client = create_pinned_async_client(resolver=resolver)

    class CompressedPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
            return httpcore.Response(
                status=200,
                headers=[(b"content-encoding", b"gzip")],
                content=b"compressed",
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", CompressedPool)
    try:
        with pytest.raises(UnsupportedContentEncodingError):
            await client.get("https://example.com/")
    finally:
        await client.aclose()


async def test_redirect_is_refused_and_oversized_body_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The transport's redirect and size checks are exercised through the
    # public client by monkeypatching the pool used for one request.
    resolver = FakeResolver({"example.com": ["93.184.216.34"]})
    client = create_pinned_async_client(resolver=resolver, max_response_bytes=4)

    class RedirectPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs

        async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
            return httpcore.Response(
                status=302,
                headers=[(b"location", b"https://example.com/next")],
                content=b"",
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", RedirectPool)
    with pytest.raises(RedirectNotAllowedError):
        await client.get("https://example.com/")

    class OversizedPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
            return httpcore.Response(status=200, headers=[], content=b"12345")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", OversizedPool)
    with pytest.raises(ResponseTooLargeError):
        await client.get("https://example.com/")
    await client.aclose()
