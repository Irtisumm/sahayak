"""S3-compatible artifact object store with SHA-256 verification and retries.

The store is intentionally provider-agnostic: it drives an injected
:class:`ObjectTransport` and holds no SDK imports. Upload semantics are
idempotent at deterministic keys, downloads are bounded and integrity-checked,
and every retryable/ambiguous outcome is surfaced explicitly rather than being
reported as success.
"""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import structlog

from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import (
    ArtifactConflictError,
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    ArtifactTooLargeError,
    R2ConfigurationError,
    StorageUnavailableError,
    UploadOutcomeUnknownError,
)
from core.cloud.keys import validate_object_key
from core.cloud.transport import (
    ObjectInfo,
    ObjectPayload,
    ObjectTransport,
    ObjectTransportError,
)

log = structlog.get_logger("core.cloud.r2_store")

Sleep = Callable[[float], Awaitable[None]]
T = TypeVar("T")

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CONTENT_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")
_MAX_RETRY_DELAY_SECONDS = 30.0
_DEFAULT_CONTENT_TYPE = "application/octet-stream"


def normalize_sha256(value: str) -> str:
    """Validate/normalize a SHA-256 hex digest; raise ``ValueError`` safely."""

    if not isinstance(value, str):
        raise ValueError("invalid sha256 digest")
    normalized = value.strip().lower()
    if not _SHA256.fullmatch(normalized):
        raise ValueError("invalid sha256 digest")
    return normalized


def normalize_content_type(value: str) -> str:
    """Validate/normalize a media type to lowercase base type (no parameters)."""

    if not isinstance(value, str):
        raise ValueError("invalid content type")
    base = value.strip().lower().split(";", 1)[0].strip()
    if not _CONTENT_TYPE.fullmatch(base):
        raise ValueError("invalid content type")
    return base


def guess_content_type(path_name: str) -> str:
    """Guess a conservative media type for a local artifact filename."""

    guessed: str | None = None
    try:
        guessed, _ = mimetypes.guess_type(path_name)
    except (TypeError, ValueError):
        guessed = None
    if guessed:
        try:
            return normalize_content_type(guessed)
        except ValueError:
            pass
    return _DEFAULT_CONTENT_TYPE


@dataclass(frozen=True, slots=True)
class PutResult:
    key: str
    size: int
    sha256: str
    content_type: str
    already_present: bool


@dataclass(frozen=True, slots=True)
class GetResult:
    key: str
    data: bytes
    size: int
    sha256: str
    content_type: str | None


def _metadata_sha(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if _SHA256.fullmatch(normalized) else None


class R2ArtifactStore:
    """Verified, idempotent object operations over an injectable transport."""

    def __init__(
        self,
        config: R2ArtifactConfig,
        transport: ObjectTransport | None = None,
        *,
        sleep: Sleep | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._sleep: Sleep = sleep if sleep is not None else asyncio.sleep

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    async def put_object(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str | None = None,
    ) -> PutResult:
        """Upload bytes idempotently at ``key`` and verify the stored object.

        Existing objects are accepted only when size and SHA-256 metadata match;
        different content/missing metadata is a conflict (never silently
        overwritten). A retry after an ambiguous network failure therefore sees
        its earlier successful object and reports it as already present.
        """

        transport = self._require_transport()
        key = validate_object_key(key)
        if not isinstance(data, bytes):
            raise ArtifactIntegrityError("object data must be bytes")
        if len(data) > self.config.max_artifact_bytes:
            raise ArtifactTooLargeError(
                f"artifact exceeds the configured limit of {self.config.max_artifact_bytes} bytes"
            )
        actual_sha = hashlib.sha256(data).hexdigest()
        if sha256 is not None:
            try:
                expected_sha = normalize_sha256(sha256)
            except ValueError:
                raise ArtifactIntegrityError("expected sha256 is invalid") from None
            if actual_sha != expected_sha:
                raise ArtifactIntegrityError("local data does not match the expected sha256")
        try:
            media_type = normalize_content_type(content_type)
        except ValueError:
            raise ArtifactIntegrityError("content type is invalid") from None
        result = await self._with_retries(
            "put",
            key,
            lambda: self._upload_attempt(transport, key, data, media_type, actual_sha),
        )
        return result

    async def get_object(
        self,
        key: str,
        *,
        expected_sha256: str,
        expected_size: int | None = None,
        expected_content_type: str | None = None,
    ) -> GetResult:
        """Download and verify an object before returning its bytes."""

        transport = self._require_transport()
        key = validate_object_key(key)
        try:
            expected_sha = normalize_sha256(expected_sha256)
        except ValueError:
            raise ArtifactIntegrityError("expected sha256 is invalid") from None
        if expected_size is not None:
            if (
                isinstance(expected_size, bool)
                or not isinstance(expected_size, int)
                or expected_size < 0
            ):
                raise ArtifactIntegrityError("expected size is invalid")
            if expected_size > self.config.max_artifact_bytes:
                raise ArtifactTooLargeError(
                    f"artifact exceeds the configured limit of {self.config.max_artifact_bytes} bytes"
                )
        expected_type: str | None = None
        if expected_content_type is not None:
            try:
                expected_type = normalize_content_type(expected_content_type)
            except ValueError:
                raise ArtifactIntegrityError("expected content type is invalid") from None
        result = await self._with_retries(
            "get",
            key,
            lambda: self._download_attempt(
                transport,
                key,
                expected_sha,
                expected_size,
                expected_type,
            ),
        )
        return result

    async def head_object(self, key: str) -> ObjectInfo | None:
        """Return verified-schema metadata for ``key`` with shared retry policy."""

        transport = self._require_transport()
        key = validate_object_key(key)
        return await self._with_retries(
            "head",
            key,
            lambda: self._raw_head(transport, key),
        )

    # ── internals ──────────────────────────────────────────────────────────
    def _require_transport(self) -> ObjectTransport:
        if not self.config.enabled:
            raise R2ConfigurationError("R2 artifact storage is disabled")
        if self._transport is None:
            raise R2ConfigurationError("object transport is not configured")
        return self._transport

    async def _upload_attempt(
        self,
        transport: ObjectTransport,
        key: str,
        data: bytes,
        content_type: str,
        sha256: str,
    ) -> PutResult:
        info = await self._raw_head(transport, key)
        if info is not None:
            if info.size == len(data) and _metadata_sha(info.sha256) == sha256:
                return PutResult(
                    key=key,
                    size=len(data),
                    sha256=sha256,
                    content_type=content_type,
                    already_present=True,
                )
            raise ArtifactConflictError(
                "an object already exists at this key with different content or missing integrity metadata"
            )
        await self._raw_put(transport, key, data, content_type, sha256)
        verified = await self._raw_head(transport, key)
        if verified is None:
            # The write may have landed even though its response or the
            # follow-up HEAD was lost. Retry the whole idempotent attempt.
            raise ObjectTransportError("verification_missing", retryable=True, ambiguous=True)
        if verified.size != len(data) or _metadata_sha(verified.sha256) != sha256:
            raise ArtifactIntegrityError("uploaded object did not match the verified local content")
        return PutResult(
            key=key,
            size=len(data),
            sha256=sha256,
            content_type=content_type,
            already_present=False,
        )

    async def _download_attempt(
        self,
        transport: ObjectTransport,
        key: str,
        expected_sha256: str,
        expected_size: int | None,
        expected_content_type: str | None,
    ) -> GetResult:
        info = await self._raw_head(transport, key)
        if info is None:
            raise ArtifactNotFoundError("object was not found")
        if info.size > self.config.max_artifact_bytes:
            raise ArtifactTooLargeError(
                f"remote object exceeds the configured limit of {self.config.max_artifact_bytes} bytes"
            )
        if expected_size is not None and info.size != expected_size:
            raise ArtifactIntegrityError("remote object size does not match the expected size")
        metadata_sha = _metadata_sha(info.sha256)
        if info.sha256 is not None and metadata_sha != expected_sha256:
            raise ArtifactIntegrityError("remote object metadata checksum does not match")

        payload = await self._raw_get(transport, key)
        if payload is None:
            raise ArtifactNotFoundError("object was not found")
        if (
            len(payload.data) > self.config.max_artifact_bytes
            or payload.size > self.config.max_artifact_bytes
        ):
            raise ArtifactTooLargeError(
                f"remote object exceeds the configured limit of {self.config.max_artifact_bytes} bytes"
            )
        if payload.size != len(payload.data):
            raise ArtifactIntegrityError("remote object length metadata is inconsistent")
        if expected_size is not None and len(payload.data) != expected_size:
            raise ArtifactIntegrityError("remote object size does not match the expected size")
        if info.size != len(payload.data) and expected_size is None:
            raise ArtifactIntegrityError("remote object size does not match its metadata")
        actual_sha = hashlib.sha256(payload.data).hexdigest()
        if actual_sha != expected_sha256:
            raise ArtifactIntegrityError(
                "downloaded object checksum does not match the expected sha256"
            )
        if payload.sha256 is not None and _metadata_sha(payload.sha256) != expected_sha256:
            raise ArtifactIntegrityError("downloaded object metadata checksum does not match")

        actual_type: str | None = None
        if payload.content_type is not None:
            try:
                actual_type = normalize_content_type(payload.content_type)
            except ValueError:
                raise ArtifactIntegrityError(
                    "downloaded object has an invalid content type"
                ) from None
        if expected_content_type is not None:
            if actual_type != expected_content_type:
                raise ArtifactIntegrityError("downloaded object content type does not match")
        return GetResult(
            key=key,
            data=payload.data,
            size=len(payload.data),
            sha256=actual_sha,
            content_type=actual_type,
        )

    async def _raw_head(self, transport: ObjectTransport, key: str) -> ObjectInfo | None:
        try:
            info = await transport.head(self.config.bucket, key)
        except ObjectTransportError:
            raise
        except Exception:
            raise ObjectTransportError("transport_error", retryable=False) from None
        if info is None:
            return None
        if (
            isinstance(info.size, bool)
            or not isinstance(info.size, int)
            or info.size < 0
            or (info.sha256 is not None and not isinstance(info.sha256, str))
            or (info.content_type is not None and not isinstance(info.content_type, str))
        ):
            raise ObjectTransportError("invalid_response", retryable=False)
        return info

    async def _raw_put(
        self,
        transport: ObjectTransport,
        key: str,
        data: bytes,
        content_type: str,
        sha256: str,
    ) -> None:
        try:
            await transport.put(
                self.config.bucket,
                key,
                data,
                content_type=content_type,
                sha256=sha256,
            )
        except ObjectTransportError:
            raise
        except Exception:
            # An unexpected error during a PUT may have happened after the
            # request was transmitted, so the outcome is treated as ambiguous.
            raise ObjectTransportError("transport_error", retryable=False, ambiguous=True) from None

    async def _raw_get(self, transport: ObjectTransport, key: str) -> ObjectPayload | None:
        try:
            payload = await transport.get(
                self.config.bucket,
                key,
                max_bytes=self.config.max_artifact_bytes,
            )
        except ObjectTransportError as exc:
            if exc.code == "too_large":
                raise ArtifactTooLargeError(
                    f"remote object exceeds the configured limit of {self.config.max_artifact_bytes} bytes"
                ) from None
            raise
        except Exception:
            raise ObjectTransportError("transport_error", retryable=False) from None
        if payload is None:
            return None
        if (
            not isinstance(payload.data, bytes)
            or isinstance(payload.size, bool)
            or not isinstance(payload.size, int)
            or payload.size < 0
            or (payload.sha256 is not None and not isinstance(payload.sha256, str))
            or (payload.content_type is not None and not isinstance(payload.content_type, str))
        ):
            raise ObjectTransportError("invalid_response", retryable=False)
        return payload

    async def _with_retries(
        self,
        operation: str,
        key: str,
        attempt_fn: Callable[[], Awaitable[T]],
    ) -> T:
        max_attempts = self.config.max_attempts
        ambiguous_any = False
        for attempt in range(1, max_attempts + 1):
            try:
                return await attempt_fn()
            except ObjectTransportError as exc:
                if operation == "put" and exc.ambiguous:
                    ambiguous_any = True
                if exc.retryable and attempt < max_attempts:
                    delay = min(
                        self.config.retry_backoff_seconds * (2 ** (attempt - 1)),
                        _MAX_RETRY_DELAY_SECONDS,
                    )
                    log.warning(
                        "r2_artifact.retry_scheduled",
                        operation=operation,
                        key=key,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        transport_code=exc.code,
                        ambiguous=exc.ambiguous,
                    )
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                log.error(
                    "r2_artifact.operation_failed",
                    operation=operation,
                    key=key,
                    attempts=attempt,
                    transport_code=exc.code,
                    retryable=exc.retryable,
                    ambiguous=ambiguous_any,
                )
                if operation == "put" and ambiguous_any:
                    raise UploadOutcomeUnknownError(
                        "upload outcome is unknown after the request may have reached storage; "
                        "retrying the same operation is idempotent",
                        retryable=exc.retryable,
                        ambiguous=True,
                        attempts=attempt,
                        transport_code=exc.code,
                    ) from None
                raise StorageUnavailableError(
                    f"object storage request failed ({exc.code})",
                    retryable=exc.retryable,
                    ambiguous=ambiguous_any,
                    attempts=attempt,
                    transport_code=exc.code,
                ) from None
        # The loop always returns or raises; this is only for type narrowing.
        raise StorageUnavailableError(  # pragma: no cover
            "object storage request failed",
            attempts=max_attempts,
        )


__all__ = [
    "GetResult",
    "PutResult",
    "R2ArtifactStore",
    "Sleep",
    "guess_content_type",
    "normalize_content_type",
    "normalize_sha256",
]
