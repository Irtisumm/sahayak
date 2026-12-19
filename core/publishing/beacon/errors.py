"""Structured, credential-safe errors for optional beacon.host publishing.

Provider responses, request URLs (presigned upload URLs contain signatures),
and transport exception text are deliberately never copied into these errors.
Callers log :func:`safe_log_fields` instead of formatting an underlying
exception.
"""

from __future__ import annotations

import re

_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


class BeaconError(Exception):
    """Base error carrying only static, locally authored diagnostic fields."""

    default_code = "beacon_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
        status: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code or self.default_code
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.status = status if isinstance(status, int) and 100 <= status <= 599 else None
        self.provider_code = (
            provider_code
            if provider_code is not None and _SAFE_CODE.fullmatch(provider_code)
            else None
        )


class BeaconConfigurationError(BeaconError):
    default_code = "configuration_invalid"


class BeaconDisabledError(BeaconError):
    default_code = "beacon_disabled"


class InvalidSiteDirectoryError(BeaconError):
    default_code = "invalid_site_directory"


class InvalidSlugError(BeaconError):
    default_code = "invalid_slug"


class InvalidManifestError(BeaconError):
    default_code = "invalid_manifest"


class TooManyFilesError(InvalidManifestError):
    default_code = "too_many_files"


class SiteTooLargeError(InvalidManifestError):
    default_code = "site_too_large"


class InvalidUploadUrlError(BeaconError):
    default_code = "unsafe_upload_url"


class InvalidFinalizeUrlError(BeaconError):
    default_code = "unsafe_finalize_url"


class BeaconResponseError(BeaconError):
    default_code = "invalid_response"


class BeaconResponseTooLargeError(BeaconError):
    default_code = "response_too_large"


class BeaconHttpError(BeaconError):
    default_code = "http_error"


class BeaconTimeoutError(BeaconError):
    default_code = "timeout"


class BeaconNetworkError(BeaconError):
    default_code = "network_error"


class BeaconOutcomeUnknownError(BeaconError):
    default_code = "outcome_unknown"


def safe_log_fields(exc: BaseException) -> dict[str, object]:
    """Return fields safe to log for any exception without raw exception text.

    Unknown exceptions contribute only their type name. :class:`BeaconError`
    messages are authored locally and contain no provider text, but only
    structured fields are exposed so future wording changes cannot leak
    credentials, signed URLs, or response bodies.
    """

    if isinstance(exc, BeaconError):
        fields: dict[str, object] = {
            "error_code": exc.code,
            "retryable": exc.retryable,
            "ambiguous": exc.ambiguous,
        }
        if exc.status is not None:
            fields["status"] = exc.status
        if exc.provider_code is not None:
            fields["provider_code"] = exc.provider_code
        return fields
    return {
        "error_code": "unexpected_error",
        "error_type": type(exc).__name__,
        "ambiguous": False,
    }


__all__ = [
    "BeaconConfigurationError",
    "BeaconDisabledError",
    "BeaconError",
    "BeaconHttpError",
    "BeaconNetworkError",
    "BeaconOutcomeUnknownError",
    "BeaconResponseError",
    "BeaconResponseTooLargeError",
    "BeaconTimeoutError",
    "InvalidFinalizeUrlError",
    "InvalidManifestError",
    "InvalidSiteDirectoryError",
    "InvalidSlugError",
    "InvalidUploadUrlError",
    "SiteTooLargeError",
    "TooManyFilesError",
    "safe_log_fields",
]
