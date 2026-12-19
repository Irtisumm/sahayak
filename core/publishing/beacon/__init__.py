"""Optional Sahayak -> beacon.host static-site publishing adapter.

Disabled by default (``SAHAYAK_BEACON_ENABLED=false``). Importing this package
performs no environment reads, local file reads, or network calls.
"""

from __future__ import annotations

from core.publishing.beacon.config import (
    BEACON_BASE_URL,
    BEACON_CLIENT_ID,
    ENV_NAMES,
    BeaconConfig,
    slug_is_valid,
)
from core.publishing.beacon.errors import (
    BeaconConfigurationError,
    BeaconDisabledError,
    BeaconError,
    BeaconHttpError,
    BeaconNetworkError,
    BeaconOutcomeUnknownError,
    BeaconResponseError,
    BeaconResponseTooLargeError,
    BeaconTimeoutError,
    InvalidFinalizeUrlError,
    InvalidManifestError,
    InvalidSiteDirectoryError,
    InvalidSlugError,
    InvalidUploadUrlError,
    SiteTooLargeError,
    TooManyFilesError,
    safe_log_fields,
)
from core.publishing.beacon.manifest import (
    SiteFile,
    SiteManifest,
    build_site_manifest,
    content_type_for,
    validate_site_path,
)
from core.publishing.beacon.publisher import (
    BeaconPublisher,
    BeaconPublishResult,
    publish_generated_site,
)

__all__ = [
    "BEACON_BASE_URL",
    "BEACON_CLIENT_ID",
    "ENV_NAMES",
    "BeaconConfig",
    "BeaconConfigurationError",
    "BeaconDisabledError",
    "BeaconError",
    "BeaconHttpError",
    "BeaconNetworkError",
    "BeaconOutcomeUnknownError",
    "BeaconPublishResult",
    "BeaconPublisher",
    "BeaconResponseError",
    "BeaconResponseTooLargeError",
    "BeaconTimeoutError",
    "InvalidFinalizeUrlError",
    "InvalidManifestError",
    "InvalidSiteDirectoryError",
    "InvalidSlugError",
    "InvalidUploadUrlError",
    "SiteFile",
    "SiteManifest",
    "SiteTooLargeError",
    "TooManyFilesError",
    "build_site_manifest",
    "content_type_for",
    "publish_generated_site",
    "safe_log_fields",
    "slug_is_valid",
    "validate_site_path",
]
