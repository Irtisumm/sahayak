"""Structured, credential-safe errors for optional cloud artifact storage.

Provider/transport exception text is deliberately never copied into these
errors: S3-compatible SDK errors may include request URLs, headers, or signed
credential material. Callers log :func:`safe_log_fields` instead of formatting
an underlying exception.
"""

from __future__ import annotations

import re

_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


class CloudArtifactError(Exception):
    """Base error carrying only static/safe diagnostic fields."""

    default_code = "cloud_artifact_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
        attempts: int = 0,
        transport_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code or self.default_code
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.attempts = attempts
        self.transport_code = (
            transport_code
            if transport_code is not None and _SAFE_CODE.fullmatch(transport_code)
            else None
        )


class R2ConfigurationError(CloudArtifactError):
    default_code = "configuration_invalid"


class SdkUnavailableError(CloudArtifactError):
    default_code = "sdk_unavailable"


class InvalidObjectKeyError(CloudArtifactError):
    default_code = "invalid_object_key"


class InvalidArtifactPathError(CloudArtifactError):
    default_code = "invalid_artifact_path"


class InvalidManifestError(CloudArtifactError):
    default_code = "invalid_manifest"


class ArtifactTooLargeError(CloudArtifactError):
    default_code = "artifact_too_large"


class ArtifactIntegrityError(CloudArtifactError):
    default_code = "integrity_mismatch"


class ArtifactConflictError(CloudArtifactError):
    default_code = "object_conflict"


class ArtifactNotFoundError(CloudArtifactError):
    default_code = "not_found"


class LocalArtifactError(CloudArtifactError):
    default_code = "local_artifact_unavailable"


class StorageUnavailableError(CloudArtifactError):
    default_code = "storage_unavailable"


class UploadOutcomeUnknownError(CloudArtifactError):
    default_code = "upload_outcome_unknown"


class RestoreTargetExistsError(CloudArtifactError):
    default_code = "restore_target_exists"


def safe_log_fields(exc: BaseException) -> dict[str, object]:
    """Return fields safe to log for any exception without its raw message.

    Unknown exceptions contribute only their type name. For
    :class:`CloudArtifactError` the message is authored locally and contains no
    provider text, but we still expose only structured fields so a future error
    wording change cannot accidentally log sensitive material.
    """

    if isinstance(exc, CloudArtifactError):
        fields: dict[str, object] = {
            "error_code": exc.code,
            "retryable": exc.retryable,
            "ambiguous": exc.ambiguous,
            "attempts": exc.attempts,
        }
        if exc.transport_code is not None:
            fields["transport_code"] = exc.transport_code
        return fields
    return {
        "error_code": "unexpected_error",
        "error_type": type(exc).__name__,
        "ambiguous": False,
        "attempts": 0,
    }


__all__ = [
    "ArtifactConflictError",
    "ArtifactIntegrityError",
    "ArtifactNotFoundError",
    "ArtifactTooLargeError",
    "CloudArtifactError",
    "InvalidArtifactPathError",
    "InvalidManifestError",
    "InvalidObjectKeyError",
    "LocalArtifactError",
    "R2ConfigurationError",
    "RestoreTargetExistsError",
    "SdkUnavailableError",
    "StorageUnavailableError",
    "UploadOutcomeUnknownError",
    "safe_log_fields",
]
