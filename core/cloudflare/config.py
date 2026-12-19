"""Validated configuration for optional Cloudflare public-site publishing.

The feature is disabled by default and requires no environment values while
disabled. Nothing here reads ``os.environ`` at import time or imports a network
SDK. Bucket/endpoint/credentials come from the existing, separate
``SAHAYAK_R2_*`` configuration (see ``core/cloud/config.py``); this module only
owns the public-publishing prefix, site slug, and size/count limits.

The public prefix must be disjoint from the private R2 artifact prefix; that
cross-configuration check happens in :mod:`core.cloudflare.publish` when both
features are enabled and the values are known.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from core.cloud.errors import InvalidObjectKeyError
from core.cloud.keys import validate_prefix
from core.cloudflare.errors import CloudflareConfigurationError

DEFAULT_PREFIX = "sahayak/public"
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
HARD_MAX_FILE_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
HARD_MAX_TOTAL_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_FILES = 128
HARD_MAX_FILES = 256

ENV_NAMES: dict[str, str] = {
    "enabled": "SAHAYAK_CF_PUBLISH_ENABLED",
    "site": "SAHAYAK_CF_PUBLISH_SITE",
    "prefix": "SAHAYAK_CF_PUBLISH_PREFIX",
    "max_file_bytes": "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES",
    "max_total_bytes": "SAHAYAK_CF_PUBLISH_MAX_TOTAL_BYTES",
    "max_files": "SAHAYAK_CF_PUBLISH_MAX_FILES",
}

_SITE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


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


def _normalize_site(value: object, issues: list[tuple[str, str]]) -> str:
    site = _as_text(value).strip()
    if not site:
        return ""
    if not _SITE.fullmatch(site):
        issues.append(
            (
                _env("site"),
                "must be 1-48 lowercase letters, digits, or hyphens, starting with a letter or digit",
            )
        )
        return ""
    return site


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


def _validate_int_field(
    field_name: str,
    value: object,
    minimum: int,
    maximum: int,
    issues: list[tuple[str, str]],
) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        issues.append((_env(field_name), f"must be an integer between {minimum} and {maximum}"))
    elif not minimum <= value <= maximum:
        issues.append((_env(field_name), f"must be an integer between {minimum} and {maximum}"))


@dataclass(frozen=True, slots=True)
class CloudflarePublishConfig:
    """Validated public-site publishing settings (disabled by default)."""

    enabled: bool = False
    site: str = ""
    prefix: str = DEFAULT_PREFIX
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    max_files: int = DEFAULT_MAX_FILES

    def __post_init__(self) -> None:
        issues: list[tuple[str, str]] = []
        if not isinstance(self.enabled, bool):
            issues.append((_env("enabled"), "must be true or false"))
        if not isinstance(self.site, str):
            issues.append((_env("site"), "must be a string"))
        elif self.site and not _SITE.fullmatch(self.site):
            issues.append(
                (
                    _env("site"),
                    "must be 1-48 lowercase letters, digits, or hyphens, starting with a letter or digit",
                )
            )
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
        _validate_int_field("max_file_bytes", self.max_file_bytes, 1, HARD_MAX_FILE_BYTES, issues)
        _validate_int_field(
            "max_total_bytes", self.max_total_bytes, 1, HARD_MAX_TOTAL_BYTES, issues
        )
        _validate_int_field("max_files", self.max_files, 1, HARD_MAX_FILES, issues)
        if self.enabled and not self.site:
            issues.append((_env("site"), "is required when enabled"))
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise CloudflareConfigurationError(
                f"invalid Cloudflare public-site configuration ({details})"
            )
        object.__setattr__(self, "site", self.site.strip())

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> CloudflarePublishConfig:
        """Build validated settings from an explicit map or ``os.environ``."""

        source = os.environ if environ is None else environ
        values: dict[str, object] = {}
        for field_name, env_name in ENV_NAMES.items():
            if env_name in source:
                values[field_name] = source[env_name]
        return cls._from_values(values)

    @classmethod
    def from_settings(cls, settings: object) -> CloudflarePublishConfig:
        """Read matching ``sahayak_cf_publish_*`` attributes from Settings."""

        values: dict[str, object] = {}
        for env_name in ENV_NAMES.values():
            attribute = env_name.lower()
            if hasattr(settings, attribute):
                values[attribute.removeprefix("sahayak_cf_publish_")] = getattr(settings, attribute)
        return cls._from_values(values)

    @classmethod
    def _from_values(cls, values: Mapping[str, object]) -> CloudflarePublishConfig:
        issues: list[tuple[str, str]] = []
        enabled = _parse_bool("enabled", values.get("enabled"), False, issues)
        site = _normalize_site(values.get("site", ""), issues)
        prefix = _normalize_prefix(values.get("prefix", DEFAULT_PREFIX), issues)
        max_file_bytes = _parse_int(
            "max_file_bytes",
            values.get("max_file_bytes"),
            DEFAULT_MAX_FILE_BYTES,
            1,
            HARD_MAX_FILE_BYTES,
            issues,
        )
        max_total_bytes = _parse_int(
            "max_total_bytes",
            values.get("max_total_bytes"),
            DEFAULT_MAX_TOTAL_BYTES,
            1,
            HARD_MAX_TOTAL_BYTES,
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
        raw_site = _as_text(values.get("site", "")).strip()
        if enabled and not raw_site:
            issues.append((_env("site"), "is required when enabled"))
        if issues:
            details = "; ".join(f"{env_name}: {message}" for env_name, message in issues)
            raise CloudflareConfigurationError(
                f"invalid Cloudflare public-site configuration ({details})"
            )
        return cls(
            enabled=enabled,
            site=site,
            prefix=prefix,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
            max_files=max_files,
        )


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_PREFIX",
    "ENV_NAMES",
    "HARD_MAX_FILES",
    "HARD_MAX_FILE_BYTES",
    "HARD_MAX_TOTAL_BYTES",
    "CloudflarePublishConfig",
]
