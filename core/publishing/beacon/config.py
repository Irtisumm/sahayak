"""Environment-driven, validated configuration for optional Beacon publishing.

Nothing here reads the process environment at import time. Call
:meth:`BeaconConfig.from_env` or :meth:`BeaconConfig.from_settings` explicitly.
The destination is disabled by default and requires no credentials while
disabled. Validation failures name only environment variables and generic
rules; credential values are never included in errors or reprs.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from core.publishing.beacon.errors import BeaconConfigurationError

# Official API base URL verified from https://beacon.host/openapi.json
# (servers[0].url). It is deliberately not configurable: credentials must only
# ever be sent to this verified origin.
BEACON_BASE_URL = "https://beacon.host"
# Optional client identifier documented at https://beacon.host/skill.md.
BEACON_CLIENT_ID = "sahayak/0.1.0"

DEFAULT_TIMEOUT_SECONDS = 30.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SITE_BYTES = 25 * 1024 * 1024
HARD_MAX_SITE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_FILES = 1_000
HARD_MAX_FILES = 10_000  # Beacon's documented per-version cap.
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
HARD_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

ENV_NAMES: dict[str, str] = {
    "enabled": "SAHAYAK_BEACON_ENABLED",
    "api_key": "SAHAYAK_BEACON_API_KEY",
    "slug": "SAHAYAK_BEACON_SLUG",
    "update_existing": "SAHAYAK_BEACON_UPDATE_EXISTING",
    "timeout_seconds": "SAHAYAK_BEACON_TIMEOUT_SECONDS",
    "max_site_bytes": "SAHAYAK_BEACON_MAX_SITE_BYTES",
    "max_files": "SAHAYAK_BEACON_MAX_FILES",
    "max_response_bytes": "SAHAYAK_BEACON_MAX_RESPONSE_BYTES",
}

# MCP docs state: slug is 3-63 lowercase letters, digits and hyphens.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
# Beacon API keys are documented as "chk_..." (OpenAPI bearerFormat).
_API_KEY = re.compile(r"^chk_[A-Za-z0-9_-]{8,255}$")


def _env(field_name: str) -> str:
    return ENV_NAMES[field_name]


def slug_is_valid(value: str) -> bool:
    """Return whether ``value`` is a Beacon site slug (3-63 lowercase a-z0-9-)."""

    return isinstance(value, str) and _SLUG.fullmatch(value) is not None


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


def _normalize_slug(value: object, issues: list[tuple[str, str]]) -> str:
    slug = _as_text(value).strip()
    if not slug:
        return ""
    if not _SLUG.fullmatch(slug):
        issues.append(
            (
                _env("slug"),
                "must be 3-63 lowercase letters, digits, or hyphens, starting and ending alphanumeric",
            )
        )
        return ""
    return slug


def _validate_api_key(value: object, issues: list[tuple[str, str]]) -> str:
    api_key = _as_text(value).strip()
    if not api_key:
        issues.append((_env("api_key"), "is required when enabled"))
        return ""
    if not _API_KEY.fullmatch(api_key):
        # Never echo the supplied value.
        issues.append((_env("api_key"), "has an invalid format (expected chk_...)"))
        return ""
    return api_key


@dataclass(frozen=True, slots=True)
class BeaconConfig:
    """Validated beacon.host publishing settings (disabled by default)."""

    enabled: bool = False
    api_key: str = field(default="", repr=False)
    slug: str = ""
    update_existing: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_site_bytes: int = DEFAULT_MAX_SITE_BYTES
    max_files: int = DEFAULT_MAX_FILES
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        issues: list[tuple[str, str]] = []
        if not isinstance(self.enabled, bool):
            issues.append((_env("enabled"), "must be true or false"))
        if not isinstance(self.update_existing, bool):
            issues.append((_env("update_existing"), "must be true or false"))
        slug = _normalize_slug(self.slug, issues)
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(
            self.timeout_seconds, bool
        ):
            issues.append(
                (
                    _env("timeout_seconds"),
                    f"must be a number between {MIN_TIMEOUT_SECONDS:g} and {MAX_TIMEOUT_SECONDS:g}",
                )
            )
        elif not math.isfinite(float(self.timeout_seconds)) or not (
            MIN_TIMEOUT_SECONDS <= float(self.timeout_seconds) <= MAX_TIMEOUT_SECONDS
        ):
            issues.append(
                (
                    _env("timeout_seconds"),
                    f"must be a number between {MIN_TIMEOUT_SECONDS:g} and {MAX_TIMEOUT_SECONDS:g}",
                )
            )
        if not isinstance(self.max_site_bytes, int) or isinstance(self.max_site_bytes, bool):
            issues.append(
                (
                    _env("max_site_bytes"),
                    f"must be an integer between 1 and {HARD_MAX_SITE_BYTES}",
                )
            )
        elif not 1 <= self.max_site_bytes <= HARD_MAX_SITE_BYTES:
            issues.append(
                (
                    _env("max_site_bytes"),
                    f"must be an integer between 1 and {HARD_MAX_SITE_BYTES}",
                )
            )
        if not isinstance(self.max_files, int) or isinstance(self.max_files, bool):
            issues.append((_env("max_files"), f"must be an integer between 1 and {HARD_MAX_FILES}"))
        elif not 1 <= self.max_files <= HARD_MAX_FILES:
            issues.append((_env("max_files"), f"must be an integer between 1 and {HARD_MAX_FILES}"))
        if not isinstance(self.max_response_bytes, int) or isinstance(
            self.max_response_bytes, bool
        ):
            issues.append(
                (
                    _env("max_response_bytes"),
                    f"must be an integer between 1024 and {HARD_MAX_RESPONSE_BYTES}",
                )
            )
        elif not 1024 <= self.max_response_bytes <= HARD_MAX_RESPONSE_BYTES:
            issues.append(
                (
                    _env("max_response_bytes"),
                    f"must be an integer between 1024 and {HARD_MAX_RESPONSE_BYTES}",
                )
            )
        if self.update_existing and not slug:
            issues.append(
                (
                    _env("slug"),
                    f"is required when {_env('update_existing')} is true",
                )
            )
        api_key = _as_text(self.api_key).strip()
        if self.enabled:
            api_key = _validate_api_key(self.api_key, issues)
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise BeaconConfigurationError(f"invalid Beacon configuration ({details})")
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "slug", slug)

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, prefix: str = ""
    ) -> BeaconConfig:
        """Build validated settings from explicit values or ``os.environ``.

        ``prefix`` overrides ``SAHAYAK_BEACON_`` in variable names (tests may
        use an isolated prefix). This method never reads a ``.env`` file and is
        never called at import time.
        """

        source = os.environ if environ is None else environ
        env_prefix = prefix or "SAHAYAK_BEACON_"
        values: dict[str, object] = {}
        for field_name, env_name in ENV_NAMES.items():
            name = env_name
            if env_prefix != "SAHAYAK_BEACON_":
                name = env_name.replace("SAHAYAK_BEACON_", env_prefix, 1)
            if name in source:
                values[field_name] = source[name]
        return cls._from_values(values)

    @classmethod
    def from_settings(cls, settings: object) -> BeaconConfig:
        """Read matching ``sahayak_beacon_*`` attributes from application Settings."""

        values: dict[str, object] = {}
        for field_name, env_name in ENV_NAMES.items():
            attribute = env_name.lower()
            if hasattr(settings, attribute):
                values[field_name] = getattr(settings, attribute)
        return cls._from_values(values)

    @classmethod
    def _from_values(cls, values: Mapping[str, object]) -> BeaconConfig:
        issues: list[tuple[str, str]] = []
        enabled = _parse_bool("enabled", values.get("enabled"), False, issues)
        api_key = _as_text(values.get("api_key", "")).strip()
        slug = _normalize_slug(values.get("slug", ""), issues)
        update_existing = _parse_bool(
            "update_existing", values.get("update_existing"), False, issues
        )
        timeout_seconds = _parse_float(
            "timeout_seconds",
            values.get("timeout_seconds"),
            DEFAULT_TIMEOUT_SECONDS,
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
            issues,
        )
        max_site_bytes = _parse_int(
            "max_site_bytes",
            values.get("max_site_bytes"),
            DEFAULT_MAX_SITE_BYTES,
            1,
            HARD_MAX_SITE_BYTES,
            issues,
        )
        max_files = _parse_int(
            "max_files",
            values.get("max_files"),
            DEFAULT_MAX_FILES,
            1,
            HARD_MAX_FILES,
            issues,
        )
        max_response_bytes = _parse_int(
            "max_response_bytes",
            values.get("max_response_bytes"),
            DEFAULT_MAX_RESPONSE_BYTES,
            1024,
            HARD_MAX_RESPONSE_BYTES,
            issues,
        )
        if update_existing and not slug:
            issues.append(
                (
                    _env("slug"),
                    f"is required when {_env('update_existing')} is true",
                )
            )
        if enabled:
            _validate_api_key(api_key, issues)
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise BeaconConfigurationError(f"invalid Beacon configuration ({details})")
        return cls(
            enabled=enabled,
            api_key=api_key,
            slug=slug,
            update_existing=update_existing,
            timeout_seconds=timeout_seconds,
            max_site_bytes=max_site_bytes,
            max_files=max_files,
            max_response_bytes=max_response_bytes,
        )


__all__ = [
    "BEACON_BASE_URL",
    "BEACON_CLIENT_ID",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_MAX_SITE_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "ENV_NAMES",
    "HARD_MAX_FILES",
    "HARD_MAX_RESPONSE_BYTES",
    "HARD_MAX_SITE_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "BeaconConfig",
    "slug_is_valid",
]
