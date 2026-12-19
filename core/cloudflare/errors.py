"""Credential-safe errors for optional Cloudflare publishing.

All errors derive from :class:`core.cloud.errors.CloudArtifactError`, so
:func:`core.cloud.errors.safe_log_fields` already handles them and provider
exception text is never chained or formatted into logs. Error messages are
authored locally and contain environment variable names and generic rules only,
never credential values.
"""

from __future__ import annotations

from core.cloud.errors import CloudArtifactError


class CloudflareConfigurationError(CloudArtifactError):
    """Invalid or incomplete Cloudflare publishing configuration."""

    default_code = "configuration_invalid"


class PublicSitePublishError(CloudArtifactError):
    """A safe, locally authored public-site publishing failure."""

    default_code = "public_site_publish_error"


__all__ = ["CloudflareConfigurationError", "PublicSitePublishError"]
