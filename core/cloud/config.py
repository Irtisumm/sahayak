"""Environment-driven, validated configuration for optional R2/S3 artifacts.

Nothing here reads the process environment at import time. Call
:meth:`R2ArtifactConfig.from_env` or :meth:`R2ArtifactConfig.from_settings`
explicitly. The feature is disabled by default and requires no credentials or
endpoint while disabled. Validation failures name only environment variables
and generic rules; credential values are never included in errors or reprs.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from core.cloud.errors import R2ConfigurationError
from core.cloud.keys import InvalidObjectKeyError, validate_prefix

DEFAULT_PREFIX = "sahayak/artifacts"
DEFAULT_REGION = "auto"
DEFAULT_MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
HARD_MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_RETRIES = 3
HARD_MAX_RETRIES = 5
DEFAULT_RETRY_BACKOFF_SECONDS = 0.5
MAX_RETRY_BACKOFF_SECONDS = 30.0

ENV_NAMES: dict[str, str] = {
    "enabled": "SAHAYAK_R2_ENABLED",
    "endpoint": "SAHAYAK_R2_ENDPOINT",
    "bucket": "SAHAYAK_R2_BUCKET",
    "prefix": "SAHAYAK_R2_PREFIX",
    "region": "SAHAYAK_R2_REGION",
    "access_key_id": "SAHAYAK_R2_ACCESS_KEY_ID",
    "secret_access_key": "SAHAYAK_R2_SECRET_ACCESS_KEY",
    "max_artifact_bytes": "SAHAYAK_R2_MAX_ARTIFACT_BYTES",
    "timeout_seconds": "SAHAYAK_R2_TIMEOUT_SECONDS",
    "max_retries": "SAHAYAK_R2_MAX_RETRIES",
    "retry_backoff_seconds": "SAHAYAK_R2_RETRY_BACKOFF_SECONDS",
}

_BUCKET = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
_REGION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_ACCESS_KEY = re.compile(r"^[A-Za-z0-9._-]{3,128}$")


def _env(field_name: str) -> str:
    return ENV_NAMES[field_name]


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    get_secret = getattr(value, "get_secret_value", None)
    if callable(get_secret):
        secret = get_secret()
        return secret if isinstance(secret, str) else str(secret)
    return str(value)


def _parse_bool(
    field_name: str, value: object, default: bool, issues: list[tuple[str, str]]
) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return default
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    issues.append((_env(field_name), "must be true or false"))
    return default


def _parse_int(
    field_name: str,
    value: object,
    default: int,
    minimum: int,
    maximum: int,
    issues: list[tuple[str, str]],
) -> int:
    if value is None:
        return default
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip(), 10)
        except ValueError:
            parsed = None
    if parsed is None:
        issues.append((_env(field_name), f"must be an integer between {minimum} and {maximum}"))
        return default
    if parsed < minimum or parsed > maximum:
        issues.append((_env(field_name), f"must be an integer between {minimum} and {maximum}"))
        return default
    return parsed


def _parse_float(
    field_name: str,
    value: object,
    default: float,
    minimum: float,
    maximum: float,
    issues: list[tuple[str, str]],
) -> float:
    if value is None:
        return default
    parsed: float | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            parsed = None
    if parsed is None or not math.isfinite(parsed):
        issues.append((_env(field_name), f"must be a number between {minimum} and {maximum}"))
        return default
    if parsed < minimum or parsed > maximum:
        issues.append((_env(field_name), f"must be a number between {minimum} and {maximum}"))
        return default
    return parsed


def _normalize_endpoint(value: object, issues: list[tuple[str, str]]) -> str:
    endpoint = _as_text(value).strip()
    if not endpoint:
        return ""
    if any(ord(char) < 32 or ord(char) == 127 or char == " " for char in endpoint):
        issues.append((_env("endpoint"), "must be an https:// URL without whitespace"))
        return ""
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        issues.append((_env("endpoint"), "must be a valid https:// URL"))
        return ""
    if parts.scheme.lower() != "https":
        issues.append((_env("endpoint"), "must use the https:// scheme"))
        return ""
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        issues.append((_env("endpoint"), "must be an https:// URL without embedded credentials"))
        return ""
    if parts.query or parts.fragment:
        issues.append((_env("endpoint"), "must not include a query string or fragment"))
        return ""
    if parts.path not in {"", "/"}:
        issues.append((_env("endpoint"), "must be a root https:// URL without a path"))
        return ""
    if parts.netloc.endswith(":") or (port is not None and not 1 <= port <= 65535):
        issues.append((_env("endpoint"), "must be a valid https:// URL"))
        return ""
    host = parts.hostname
    host_part = f"[{host}]" if ":" in host else host
    normalized = f"https://{host_part}"
    if port is not None and port != 443:
        normalized += f":{port}"
    return normalized


def _normalize_bucket(value: object, issues: list[tuple[str, str]]) -> str:
    bucket = _as_text(value).strip()
    if not bucket:
        return ""
    if not _BUCKET.fullmatch(bucket):
        issues.append(
            (
                _env("bucket"),
                "must be 3-63 lowercase letters, digits, or hyphens, starting and ending alphanumeric",
            )
        )
        return ""
    return bucket


def _normalize_prefix(value: object, issues: list[tuple[str, str]]) -> str:
    prefix = _as_text(value).strip()
    if not prefix:
        issues.append((_env("prefix"), "must not be empty"))
        return DEFAULT_PREFIX
    try:
        return validate_prefix(prefix)
    except InvalidObjectKeyError:
        issues.append(
            (
                _env("prefix"),
                "must be slash-separated segments of letters, digits, '.', '_', or '-', with no traversal",
            )
        )
        return DEFAULT_PREFIX


def _normalize_region(value: object, issues: list[tuple[str, str]]) -> str:
    region = _as_text(value).strip()
    if not region:
        issues.append((_env("region"), "must not be empty"))
        return DEFAULT_REGION
    if not _REGION.fullmatch(region):
        issues.append((_env("region"), "must contain only letters, digits, and hyphens"))
        return DEFAULT_REGION
    return region


@dataclass(frozen=True, slots=True)
class R2ArtifactConfig:
    """Validated S3-compatible artifact-store settings (disabled by default)."""

    enabled: bool = False
    endpoint: str = ""
    bucket: str = ""
    prefix: str = DEFAULT_PREFIX
    region: str = DEFAULT_REGION
    access_key_id: str = field(default="", repr=False)
    secret_access_key: str = field(default="", repr=False)
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS

    def __post_init__(self) -> None:
        # Direct construction is validated with the same static rules as
        # environment loading, so a caller cannot bypass config enforcement.
        issues: list[tuple[str, str]] = []
        if not isinstance(self.enabled, bool):
            issues.append((_env("enabled"), "must be true or false"))
        if not isinstance(self.prefix, str):
            issues.append((_env("prefix"), "must be a string"))
        else:
            try:
                validate_prefix(self.prefix)
            except InvalidObjectKeyError:
                issues.append(
                    (
                        _env("prefix"),
                        "must be slash-separated segments of letters, digits, '.', '_', or '-', with no traversal",
                    )
                )
        endpoint = _normalize_endpoint(self.endpoint, issues)
        bucket = _normalize_bucket(self.bucket, issues)
        region = _normalize_region(self.region, issues)
        if not isinstance(self.max_artifact_bytes, int) or isinstance(
            self.max_artifact_bytes, bool
        ):
            issues.append(
                (
                    _env("max_artifact_bytes"),
                    f"must be an integer between 1 and {HARD_MAX_ARTIFACT_BYTES}",
                )
            )
        elif not 1 <= self.max_artifact_bytes <= HARD_MAX_ARTIFACT_BYTES:
            issues.append(
                (
                    _env("max_artifact_bytes"),
                    f"must be an integer between 1 and {HARD_MAX_ARTIFACT_BYTES}",
                )
            )
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(
            self.timeout_seconds, bool
        ):
            issues.append(
                (
                    _env("timeout_seconds"),
                    f"must be a number between 1 and {MAX_TIMEOUT_SECONDS}",
                )
            )
        elif not math.isfinite(float(self.timeout_seconds)) or not (
            1 <= float(self.timeout_seconds) <= MAX_TIMEOUT_SECONDS
        ):
            issues.append(
                (
                    _env("timeout_seconds"),
                    f"must be a number between 1 and {MAX_TIMEOUT_SECONDS}",
                )
            )
        if not isinstance(self.max_retries, int) or isinstance(self.max_retries, bool):
            issues.append(
                (
                    _env("max_retries"),
                    f"must be an integer between 0 and {HARD_MAX_RETRIES}",
                )
            )
        elif not 0 <= self.max_retries <= HARD_MAX_RETRIES:
            issues.append(
                (
                    _env("max_retries"),
                    f"must be an integer between 0 and {HARD_MAX_RETRIES}",
                )
            )
        if not isinstance(self.retry_backoff_seconds, (int, float)) or isinstance(
            self.retry_backoff_seconds, bool
        ):
            issues.append(
                (
                    _env("retry_backoff_seconds"),
                    f"must be a number between 0 and {MAX_RETRY_BACKOFF_SECONDS}",
                )
            )
        elif not math.isfinite(float(self.retry_backoff_seconds)) or not (
            0 <= float(self.retry_backoff_seconds) <= MAX_RETRY_BACKOFF_SECONDS
        ):
            issues.append(
                (
                    _env("retry_backoff_seconds"),
                    f"must be a number between 0 and {MAX_RETRY_BACKOFF_SECONDS}",
                )
            )
        if self.enabled:
            if not endpoint:
                issues.append((_env("endpoint"), "is required when enabled"))
            if not bucket:
                issues.append((_env("bucket"), "is required when enabled"))
            access_key = _as_text(self.access_key_id).strip()
            secret_key = _as_text(self.secret_access_key).strip()
            if not access_key:
                issues.append((_env("access_key_id"), "is required when enabled"))
            elif not _ACCESS_KEY.fullmatch(access_key):
                issues.append((_env("access_key_id"), "has an invalid format"))
            if not secret_key:
                issues.append((_env("secret_access_key"), "is required when enabled"))
            elif len(secret_key) > 256 or any(
                ord(char) < 32 or ord(char) == 127 for char in secret_key
            ):
                issues.append((_env("secret_access_key"), "has an invalid format"))
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise R2ConfigurationError(f"invalid R2 artifact configuration ({details})")
        # Normalize values in place through object.__setattr__ (frozen dataclass).
        object.__setattr__(self, "endpoint", endpoint or self.endpoint)
        object.__setattr__(self, "bucket", bucket or self.bucket)
        object.__setattr__(self, "region", region)
        object.__setattr__(self, "access_key_id", _as_text(self.access_key_id).strip())
        object.__setattr__(self, "secret_access_key", _as_text(self.secret_access_key).strip())

    @property
    def max_attempts(self) -> int:
        """Total object-store attempts for one logical operation."""

        return self.max_retries + 1

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, prefix: str = ""
    ) -> R2ArtifactConfig:
        """Build validated settings from explicit values or ``os.environ``.

        ``prefix`` is the environment-variable prefix and defaults to
        ``SAHAYAK_R2_``. This method never reads a ``.env`` file and is never
        called at import time.
        """

        source = os.environ if environ is None else environ
        env_prefix = prefix or "SAHAYAK_R2_"
        values: dict[str, object] = {}
        for field_name, env_name in ENV_NAMES.items():
            name = env_name
            if env_prefix != "SAHAYAK_R2_":
                name = env_name.replace("SAHAYAK_R2_", env_prefix, 1)
            if name in source:
                values[field_name] = source[name]
        return cls._from_values(values)

    @classmethod
    def from_settings(cls, settings: object) -> R2ArtifactConfig:
        """Read matching ``sahayak_r2_*`` attributes from application Settings."""

        values: dict[str, object] = {}
        for field_name, env_name in ENV_NAMES.items():
            attribute = env_name.lower()
            if hasattr(settings, attribute):
                values[field_name] = getattr(settings, attribute)
        return cls._from_values(values)

    @classmethod
    def _from_values(cls, values: Mapping[str, object]) -> R2ArtifactConfig:
        issues: list[tuple[str, str]] = []
        enabled = _parse_bool("enabled", values.get("enabled"), False, issues)
        endpoint = _normalize_endpoint(values.get("endpoint", ""), issues)
        bucket = _normalize_bucket(values.get("bucket", ""), issues)
        prefix = _normalize_prefix(values.get("prefix", DEFAULT_PREFIX), issues)
        region = _normalize_region(values.get("region", DEFAULT_REGION), issues)
        access_key_id = _as_text(values.get("access_key_id", "")).strip()
        secret_access_key = _as_text(values.get("secret_access_key", "")).strip()
        max_artifact_bytes = _parse_int(
            "max_artifact_bytes",
            values.get("max_artifact_bytes"),
            DEFAULT_MAX_ARTIFACT_BYTES,
            1,
            HARD_MAX_ARTIFACT_BYTES,
            issues,
        )
        timeout_seconds = _parse_float(
            "timeout_seconds",
            values.get("timeout_seconds"),
            DEFAULT_TIMEOUT_SECONDS,
            1.0,
            MAX_TIMEOUT_SECONDS,
            issues,
        )
        max_retries = _parse_int(
            "max_retries",
            values.get("max_retries"),
            DEFAULT_MAX_RETRIES,
            0,
            HARD_MAX_RETRIES,
            issues,
        )
        retry_backoff_seconds = _parse_float(
            "retry_backoff_seconds",
            values.get("retry_backoff_seconds"),
            DEFAULT_RETRY_BACKOFF_SECONDS,
            0.0,
            MAX_RETRY_BACKOFF_SECONDS,
            issues,
        )
        if enabled:
            if not endpoint and not _as_text(values.get("endpoint", "")).strip():
                issues.append((_env("endpoint"), "is required when enabled"))
            if not bucket and not _as_text(values.get("bucket", "")).strip():
                issues.append((_env("bucket"), "is required when enabled"))
            if not access_key_id:
                issues.append((_env("access_key_id"), "is required when enabled"))
            elif not _ACCESS_KEY.fullmatch(access_key_id):
                issues.append((_env("access_key_id"), "has an invalid format"))
            if not secret_access_key:
                issues.append((_env("secret_access_key"), "is required when enabled"))
            elif len(secret_access_key) > 256 or any(
                ord(char) < 32 or ord(char) == 127 for char in secret_access_key
            ):
                issues.append((_env("secret_access_key"), "has an invalid format"))
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise R2ConfigurationError(f"invalid R2 artifact configuration ({details})")
        return cls(
            enabled=enabled,
            endpoint=endpoint,
            bucket=bucket,
            prefix=prefix,
            region=region,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            max_artifact_bytes=max_artifact_bytes,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
        )


__all__ = [
    "DEFAULT_MAX_ARTIFACT_BYTES",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_PREFIX",
    "DEFAULT_REGION",
    "ENV_NAMES",
    "HARD_MAX_ARTIFACT_BYTES",
    "HARD_MAX_RETRIES",
    "MAX_RETRY_BACKOFF_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "R2ArtifactConfig",
]
