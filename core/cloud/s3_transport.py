"""Optional, lazy boto3/botocore adapter for S3-compatible storage.

The SDK is imported only inside :func:`create_boto3_transport`; importing this
module has no SDK/network side effects and never reads credentials or
configuration. The transport discards raw provider exception text entirely and
maps failures to bounded, credential-free error codes for the shared retry
semantics in :mod:`core.cloud.store`.
"""

from __future__ import annotations

import asyncio
import importlib
from typing import Any, TypeGuard

from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import (
    R2ConfigurationError,
    SdkUnavailableError,
    StorageUnavailableError,
)
from core.cloud.transport import ObjectInfo, ObjectPayload, ObjectTransportError

_RETRYABLE_CODES = {
    "requesttimeout",
    "slowdown",
    "throttling",
    "throttlingexception",
    "toomanyrequests",
    "internalservererror",
    "internalerror",
    "serviceunavailable",
    "requestlimitexceeded",
}
_NETWORK_CLASS_FRAGMENTS = (
    "endpointconnectionnotset",
    "endpointconnectionerror",
    "connecttimeouterror",
    "readtimeouterror",
    "connectionclosederror",
    "connectionreseterror",
    "proxyconnectionerror",
    "ssleoerror",
    "sslerror",
    "networkerror",
    "timeouterror",
    "timeout",
)
_AUTH_CODES = {
    "invalidaccesskeyid",
    "signaturedoesnotmatch",
    "invalidtoken",
    "expiredtoken",
    "invalidclienttokenid",
}
_NOT_FOUND_CODES = {"404", "nosuchkey", "notfound"}


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _response_details(exc: Exception) -> tuple[int | None, str]:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None, ""
    status: int | None = None
    metadata = response.get("ResponseMetadata")
    if isinstance(metadata, dict):
        candidate = metadata.get("HTTPStatusCode")
        if _is_int(candidate):
            status = int(candidate)
    error = response.get("Error")
    raw_code = ""
    if isinstance(error, dict):
        candidate_code = error.get("Code")
        if isinstance(candidate_code, str):
            raw_code = candidate_code.strip().lower()
    return status, raw_code


def _is_not_found(exc: Exception) -> bool:
    status, code = _response_details(exc)
    return status == 404 or code in _NOT_FOUND_CODES


def _classify_transport_error(operation: str, exc: Exception) -> ObjectTransportError:
    status, raw_code = _response_details(exc)
    class_name = type(exc).__name__.lower()
    is_network = isinstance(exc, (TimeoutError, ConnectionError)) or any(
        fragment in class_name for fragment in _NETWORK_CLASS_FRAGMENTS
    )
    is_timeout = status == 408 or raw_code == "requesttimeout" or "timeout" in class_name

    ambiguous = False
    if status == 401 or raw_code in _AUTH_CODES:
        code, retryable = "auth_failed", False
    elif status == 403 or raw_code in {"accessdenied", "allaccessdisabled"}:
        code, retryable = "access_denied", False
    elif raw_code == "nosuchbucket":
        code, retryable = "no_such_bucket", False
    elif status == 429 or raw_code in {
        "slowdown",
        "throttling",
        "throttlingexception",
        "toomanyrequests",
        "requestlimitexceeded",
    }:
        code, retryable = "throttled", True
    elif is_timeout:
        code, retryable = "timeout", True
        ambiguous = operation == "put"
    elif is_network:
        code, retryable = "network_error", True
        ambiguous = operation == "put"
    elif (status is not None and status >= 500) or raw_code in _RETRYABLE_CODES:
        code, retryable = "server_error", True
        ambiguous = operation == "put"
    elif status == 400:
        code, retryable = "invalid_request", False
    elif status is not None and status >= 400:
        code, retryable = "client_error", False
    else:
        code, retryable = "transport_error", False
    return ObjectTransportError(code, retryable=retryable, ambiguous=ambiguous)


def _metadata_sha(response: dict[str, Any]) -> str | None:
    metadata = response.get("Metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("sha256")
    return value if isinstance(value, str) else None


def _content_type(response: dict[str, Any]) -> str | None:
    value = response.get("ContentType")
    return value if isinstance(value, str) else None


def _close_quietly(body: Any) -> None:
    close = getattr(body, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class Boto3S3Transport:
    """Adapter from the object-transport protocol to a boto3 S3 client.

    A client can be injected directly for offline tests. Normal construction
    goes through :func:`create_boto3_transport`, which alone imports the
    optional SDK.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        return await asyncio.to_thread(self._head_sync, bucket, key)

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        await asyncio.to_thread(self._put_sync, bucket, key, data, content_type, sha256)

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> ObjectPayload | None:
        return await asyncio.to_thread(self._get_sync, bucket, key, max_bytes)

    def _head_sync(self, bucket: str, key: str) -> ObjectInfo | None:
        try:
            response = self._client.head_object(Bucket=bucket, Key=key)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise _classify_transport_error("head", exc) from None
        if not isinstance(response, dict):
            raise ObjectTransportError("invalid_response", retryable=False) from None
        size = response.get("ContentLength")
        if not _is_int(size) or int(size) < 0:
            raise ObjectTransportError("invalid_response", retryable=False) from None
        return ObjectInfo(
            size=int(size),
            sha256=_metadata_sha(response),
            content_type=_content_type(response),
        )

    def _put_sync(
        self,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str,
        sha256: str,
    ) -> None:
        try:
            self._client.put_object(
                Bucket=bucket,
                Key=key,
                Body=data,
                ContentLength=len(data),
                ContentType=content_type,
                Metadata={"sha256": sha256},
            )
        except Exception as exc:
            raise _classify_transport_error("put", exc) from None

    def _get_sync(self, bucket: str, key: str, max_bytes: int) -> ObjectPayload | None:
        try:
            response = self._client.get_object(Bucket=bucket, Key=key)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise _classify_transport_error("get", exc) from None
        if not isinstance(response, dict):
            raise ObjectTransportError("invalid_response", retryable=False) from None
        body = response.get("Body")
        if body is None:
            raise ObjectTransportError("invalid_response", retryable=False) from None
        declared = response.get("ContentLength")
        if _is_int(declared) and int(declared) > max_bytes:
            _close_quietly(body)
            raise ObjectTransportError("too_large", retryable=False) from None

        chunks: list[bytes] = []
        try:
            remaining = max_bytes + 1
            while remaining > 0:
                read_size = min(65536, remaining)
                chunk = body.read(read_size)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    raise ObjectTransportError("invalid_response", retryable=False)
                raw = bytes(chunk)
                chunks.append(raw)
                remaining -= len(raw)
        except ObjectTransportError:
            raise
        except Exception:
            raise ObjectTransportError("network_error", retryable=True) from None
        finally:
            _close_quietly(body)

        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ObjectTransportError("too_large", retryable=False) from None
        if _is_int(declared) and int(declared) != len(data):
            raise ObjectTransportError("invalid_response", retryable=False) from None
        return ObjectPayload(
            data=data,
            size=len(data),
            sha256=_metadata_sha(response),
            content_type=_content_type(response),
        )


def create_boto3_transport(config: R2ArtifactConfig) -> Boto3S3Transport:
    """Construct the optional SDK transport; import the SDK only here."""

    if not config.enabled:
        raise R2ConfigurationError("R2 artifact storage is disabled")
    try:
        boto3 = importlib.import_module("boto3")
        botocore_config = importlib.import_module("botocore.config")
        config_type = botocore_config.Config
    except Exception:
        raise SdkUnavailableError(
            "boto3/botocore is required when R2 artifact storage is enabled; "
            "install the approved optional dependency"
        ) from None
    try:
        session = boto3.session.Session(
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            region_name=config.region,
        )
        sdk_config = config_type(
            signature_version="s3v4",
            # Keep botocore retries to a single request; the store owns
            # bounded retries and explicit ambiguous-outcome semantics.
            retries={"max_attempts": 1},
            connect_timeout=config.timeout_seconds,
            read_timeout=config.timeout_seconds,
        )
        client = session.client(
            "s3",
            endpoint_url=config.endpoint,
            config=sdk_config,
        )
    except Exception:
        raise StorageUnavailableError("could not initialise the S3-compatible transport") from None
    return Boto3S3Transport(client)


__all__ = ["Boto3S3Transport", "create_boto3_transport"]
