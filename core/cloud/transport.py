"""Provider-agnostic object-transport protocol and safe error type.

The artifact store depends only on this small protocol. The optional boto3/
botocore adapter lives in :mod:`core.cloud.s3_transport` and imports its SDK
only when explicitly constructed. Tests inject an in-memory transport; no
transport in this module performs I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    """Metadata returned by a HEAD request."""

    size: int
    sha256: str | None
    content_type: str | None


@dataclass(frozen=True, slots=True)
class ObjectPayload:
    """Downloaded object bytes plus metadata reported by the transport."""

    data: bytes
    size: int
    sha256: str | None
    content_type: str | None


class ObjectTransportError(Exception):
    """Transport failure stripped to a safe code and retry semantics.

    ``ambiguous`` means a mutating request may have been accepted by the store
    even though no success response arrived. Callers must not report success;
    retrying the same deterministic key is safe and idempotent.
    """

    def __init__(
        self,
        code: str,
        *,
        retryable: bool = False,
        ambiguous: bool = False,
    ) -> None:
        safe_code = code if _SAFE_CODE.fullmatch(code) else "transport_error"
        super().__init__(f"object transport failure ({safe_code})")
        self.code = safe_code
        self.retryable = retryable
        self.ambiguous = ambiguous


class ObjectTransport(Protocol):
    """Async, S3-compatible object operations required by the artifact store."""

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        """Return metadata for ``key``, or ``None`` when it does not exist."""

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        """Store ``data`` at ``key`` with its content type and SHA-256 metadata."""

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> ObjectPayload | None:
        """Return bounded object bytes, or ``None`` when it does not exist."""


__all__ = ["ObjectInfo", "ObjectPayload", "ObjectTransport", "ObjectTransportError"]
