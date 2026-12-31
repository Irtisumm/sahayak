"""HTTPS client with DNS validation, per-request IP pinning, and bounded bodies.

DNSSEC is intentionally not required: the project contract requires safe egress,
not authenticated DNS. Every answer is checked and each request connects only to
an IP from its own fresh, validated DNS lookup, preventing DNS rebinding from
changing the socket destination after validation.
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import re
import socket
import ssl
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Sequence
from typing import TYPE_CHECKING, Protocol

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend

if TYPE_CHECKING:
    from httpcore._backends.base import SOCKET_OPTION

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_IO_TIMEOUT = 10.0
DEFAULT_POOL_TIMEOUT = 5.0
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CONNECTIONS = 8
_MAX_DNS_ANSWERS = 32
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
_METADATA_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "169.254.169.254/32",  # common cloud instance metadata endpoint
        "169.254.170.2/32",  # container task credentials endpoint
        "100.100.100.200/32",  # cloud metadata endpoint
        "168.63.129.16/32",  # cloud platform virtual IP
        "64:ff9b::/96",  # well-known NAT64 embedding of IPv4 destinations
    )
)


class PinnedHTTPError(httpx.TransportError):
    """Raised when an HTTPS request violates the pinned transport policy."""


class UnsafeTargetError(PinnedHTTPError):
    """The target hostname, port, or resolved address is not safe to contact."""


class ResponseTooLargeError(PinnedHTTPError):
    """The response body exceeded the configured byte limit."""


class RedirectNotAllowedError(PinnedHTTPError):
    """The response attempted to redirect; this client never follows redirects."""


class UnsupportedContentEncodingError(PinnedHTTPError):
    """Compressed response bodies are rejected to keep decoded sizes bounded."""


class AddressResolver(Protocol):
    """Resolver contract used both by validation and by each outbound request."""

    async def resolve(self, host: str, port: int) -> Sequence[str]:
        """Return literal IPv4/IPv6 addresses without connecting to them."""


class _SystemAddressResolver:
    async def resolve(self, host: str, port: int) -> Sequence[str]:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
        return tuple(
            dict.fromkeys(str(record[4][0]).split("%", maxsplit=1)[0] for record in records)
        )


_SYSTEM_RESOLVER = _SystemAddressResolver()


def validate_hostname_port(host: str, port: int) -> str:
    """Validate and normalize a DNS hostname or IP literal and TCP port."""
    if not isinstance(host, str) or not host or len(host) > 253:
        raise UnsafeTargetError("target hostname is invalid")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise UnsafeTargetError("target port is invalid")
    normalized = host.rstrip(".").lower()
    if (
        not normalized
        or any(char in normalized for char in ("/", "\\", "@", "%", "\x00"))
        or any(ord(char) <= 32 or ord(char) == 127 for char in normalized)
    ):
        raise UnsafeTargetError("target hostname is invalid")
    try:
        literal = ipaddress.ip_address(normalized)
    except ValueError:
        try:
            ascii_host = normalized.encode("idna").decode("ascii")
        except UnicodeError:
            raise UnsafeTargetError("target hostname is invalid") from None
        labels = ascii_host.split(".")
        if (
            len(ascii_host) > 253
            or len(labels) < 2
            or any(not _HOST_LABEL.fullmatch(label) for label in labels)
        ):
            raise UnsafeTargetError("target hostname is invalid") from None
        if ascii_host == "localhost" or ascii_host.endswith((".localhost", ".local", ".internal")):
            raise UnsafeTargetError("target hostname is not publicly routable") from None
        normalized = ascii_host
    else:
        normalized = str(literal)
        if not _is_public_address(literal):
            raise UnsafeTargetError("target IP address is not publicly routable")
    return normalized


def validate_public_addresses(
    addresses: Iterable[str | ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    """Parse and validate every DNS answer, rejecting the entire set on any unsafe IP."""
    validated: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for raw_address in addresses:
        if not isinstance(raw_address, (str, ipaddress.IPv4Address, ipaddress.IPv6Address)):
            raise UnsafeTargetError("resolver returned an invalid address")
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError:
            raise UnsafeTargetError("resolver returned an invalid address") from None
        key = str(address)
        if key in seen:
            continue
        if not _is_public_address(address):
            raise UnsafeTargetError("DNS resolved to a non-public address")
        seen.add(key)
        validated.append(address)
        if len(validated) > _MAX_DNS_ANSWERS:
            raise UnsafeTargetError("resolver returned too many addresses")
    if not validated:
        raise UnsafeTargetError("hostname did not resolve to an address")
    return tuple(validated)


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id:
        return False
    candidate: ipaddress.IPv4Address | ipaddress.IPv6Address = address
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        candidate = address.ipv4_mapped
    if not candidate.is_global or candidate.is_private or candidate.is_loopback:
        return False
    if (
        candidate.is_link_local
        or candidate.is_multicast
        or candidate.is_reserved
        or candidate.is_unspecified
    ):
        return False
    return not any(
        candidate.version == network.version and candidate in network
        for network in _METADATA_NETWORKS
    )


async def resolve_and_validate_addresses(
    host: str,
    port: int,
    *,
    resolver: AddressResolver | None = None,
    timeout: float = DEFAULT_CONNECT_TIMEOUT,  # noqa: ASYNC109
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    """Resolve and validate all target addresses; share this with registry validation."""
    normalized_host = validate_hostname_port(host, port)
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not math.isfinite(float(timeout))
        or timeout <= 0
    ):
        raise ValueError("DNS timeout must be a finite positive number")
    try:
        literal = ipaddress.ip_address(normalized_host)
    except ValueError:
        selected_resolver = resolver or _SYSTEM_RESOLVER
        try:
            with anyio.fail_after(float(timeout)):
                addresses = await selected_resolver.resolve(normalized_host, port)
        except TimeoutError:
            raise UnsafeTargetError("DNS resolution timed out") from None
        except OSError:
            raise UnsafeTargetError("DNS resolution failed") from None
        if len(addresses) > _MAX_DNS_ANSWERS:
            raise UnsafeTargetError("resolver returned too many addresses") from None
        return validate_public_addresses(addresses)
    return validate_public_addresses((literal,))


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Dial only previously validated IP literals while preserving origin TLS name."""

    def __init__(
        self,
        *,
        hostname: str,
        port: int,
        addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...],
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._hostname = hostname
        self._port = port
        self._addresses = addresses
        self._backend = backend or AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if validate_hostname_port(host, port) != self._hostname or port != self._port:
            raise httpcore.ConnectError("connection origin did not match validated target")
        last_error: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in self._addresses:
            try:
                return await self._backend.connect_tcp(
                    host=str(address),
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError("no validated addresses available")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not supported")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _BoundedResponseStream(httpx.AsyncByteStream):
    def __init__(
        self,
        stream: AsyncIterable[bytes],
        pool: httpcore.AsyncConnectionPool,
        max_bytes: int,
    ) -> None:
        self._stream = stream
        self._pool = pool
        self._max_bytes = max_bytes
        self._read_bytes = 0
        self._closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                self._read_bytes += len(chunk)
                if self._read_bytes > self._max_bytes:
                    raise ResponseTooLargeError("response exceeded configured byte limit")
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._stream, "aclose", None)
            if close is not None:
                await close()
        finally:
            await self._pool.aclose()


class _PinnedAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        *,
        resolver: AddressResolver | None,
        timeout: httpx.Timeout,
        max_response_bytes: int,
        max_connections: int,
        network_backend: httpcore.AsyncNetworkBackend | None,
    ) -> None:
        self._resolver = resolver
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes
        self._max_connections = max_connections
        self._network_backend = network_backend

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise UnsafeTargetError("only HTTPS requests are allowed")
        if request.url.username or request.url.password or request.url.fragment:
            raise UnsafeTargetError("credentials and fragments are not allowed in target URLs")
        host = validate_hostname_port(request.url.host, request.url.port or 443)
        addresses = await resolve_and_validate_addresses(
            host,
            request.url.port or 443,
            resolver=self._resolver,
            timeout=self._timeout.connect or DEFAULT_CONNECT_TIMEOUT,
        )
        backend = _PinnedNetworkBackend(
            hostname=host,
            port=request.url.port or 443,
            addresses=addresses,
            backend=self._network_backend,
        )
        ssl_context = ssl.create_default_context()
        pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=self._max_connections,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=backend,
        )
        request.headers["accept-encoding"] = "identity"
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions={
                **request.extensions,
                "timeout": {
                    "connect": self._timeout.connect,
                    "read": self._timeout.read,
                    "write": self._timeout.write,
                    "pool": self._timeout.pool,
                },
            },
        )
        try:
            response = await pool.handle_async_request(core_request)
            if 300 <= response.status < 400 and b"location" in dict(response.headers):
                await response.aclose()
                raise RedirectNotAllowedError("redirect responses are not allowed")
            headers = httpx.Headers(response.headers)
            content_encoding = headers.get("content-encoding", "identity").lower().strip()
            if content_encoding not in {"", "identity"}:
                await response.aclose()
                raise UnsupportedContentEncodingError("compressed response bodies are not allowed")
            content_length = headers.get("content-length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except ValueError:
                    declared_size = -1
                if declared_size > self._max_response_bytes:
                    await response.aclose()
                    raise ResponseTooLargeError("response exceeded configured byte limit")
            return httpx.Response(
                status_code=response.status,
                headers=headers,
                stream=_BoundedResponseStream(response.stream, pool, self._max_response_bytes),  # type: ignore[arg-type]
                extensions=response.extensions,
                request=request,
            )
        except BaseException:
            await pool.aclose()
            raise

    async def aclose(self) -> None:
        return None


def create_pinned_async_client(
    *,
    resolver: AddressResolver | None = None,
    timeout: httpx.Timeout | None = None,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncClient:
    """Create an HTTPS-only client that re-resolves, validates, and pins each request.

    ``resolver`` is injectable for registry sharing and deterministic tests. The
    factory intentionally exposes no arbitrary HTTP transport override because
    that would bypass DNS validation, IP pinning, TLS hostname checks, or limits.
    Redirects are rejected (not merely followed with credentials removed).
    """
    if isinstance(max_response_bytes, bool) or not isinstance(max_response_bytes, int):
        raise ValueError("max_response_bytes must be a positive integer")
    if not 1 <= max_response_bytes <= 100 * 1024 * 1024:
        raise ValueError("max_response_bytes must be between 1 byte and 100 MiB")
    if isinstance(max_connections, bool) or not isinstance(max_connections, int):
        raise ValueError("max_connections must be a positive integer")
    if not 1 <= max_connections <= 128:
        raise ValueError("max_connections must be between 1 and 128")
    request_timeout = (
        timeout
        if timeout is not None
        else httpx.Timeout(
            connect=DEFAULT_CONNECT_TIMEOUT,
            read=DEFAULT_IO_TIMEOUT,
            write=DEFAULT_IO_TIMEOUT,
            pool=DEFAULT_POOL_TIMEOUT,
        )
    )
    timeout_values = (
        request_timeout.connect,
        request_timeout.read,
        request_timeout.write,
        request_timeout.pool,
    )
    if any(value is None for value in timeout_values):
        raise ValueError("all timeout phases must be bounded")
    if any(not math.isfinite(value) or value <= 0 for value in timeout_values if value is not None):
        raise ValueError("all timeout phases must be finite positive numbers")
    if resolver is not None and not callable(getattr(resolver, "resolve", None)):
        raise ValueError("resolver must implement async resolve(host, port)")
    return httpx.AsyncClient(
        transport=_PinnedAsyncTransport(
            resolver=resolver,
            timeout=request_timeout,
            max_response_bytes=max_response_bytes,
            max_connections=max_connections,
            network_backend=network_backend,
        ),
        timeout=request_timeout,
        follow_redirects=False,
        trust_env=False,
    )


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_IO_TIMEOUT",
    "DEFAULT_MAX_CONNECTIONS",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_POOL_TIMEOUT",
    "AddressResolver",
    "PinnedHTTPError",
    "RedirectNotAllowedError",
    "ResponseTooLargeError",
    "UnsafeTargetError",
    "UnsupportedContentEncodingError",
    "create_pinned_async_client",
    "resolve_and_validate_addresses",
    "validate_hostname_port",
    "validate_public_addresses",
]
