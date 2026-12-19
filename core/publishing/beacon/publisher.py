"""Optional beacon.host static-site publishing adapter.

Verified public API contract (https://beacon.host/openapi.json and
https://beacon.host/llms-full.txt, checked 2026-12-15):

1. ``POST https://beacon.host/v1/sites`` (or ``POST /v1/sites/<slug>/versions``
   for an owned update) with a JSON file manifest containing ``path``, ``size``,
   ``contentType`` and ``hash`` (``sha256:<64 hex>``).
2. ``PUT`` each pending file to the returned presigned ``uploadUrl`` with the
   exact declared Content-Type. Presigned URLs are not sent the API key.
3. ``POST`` the returned ``finalizeUrl`` with ``Authorization: Bearer <key>``.

Only these verified paths are used; the API origin is fixed to
``https://beacon.host``. Upload and finalize URLs returned by the API are
validated before use. No request is attempted when the feature is disabled, and
no automatic retry is performed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from core.publishing.beacon.config import (
    BEACON_BASE_URL,
    BEACON_CLIENT_ID,
    BeaconConfig,
    slug_is_valid,
)
from core.publishing.beacon.errors import (
    BeaconConfigurationError,
    BeaconError,
    BeaconHttpError,
    BeaconNetworkError,
    BeaconOutcomeUnknownError,
    BeaconResponseError,
    BeaconResponseTooLargeError,
    BeaconTimeoutError,
    InvalidFinalizeUrlError,
    InvalidSlugError,
    InvalidUploadUrlError,
    safe_log_fields,
)
from core.publishing.beacon.manifest import (
    SiteManifest,
    build_site_manifest,
    validate_site_path,
)

_VERSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PROVIDER_CODE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


@dataclass(frozen=True, slots=True)
class BeaconPublishResult:
    """Verified result of a live publish (no credentials or signed URLs)."""

    url: str
    slug: str
    version_id: str
    file_count: int
    total_bytes: int
    skipped_files: int
    updated: bool
    manifest_digest: str


@dataclass(frozen=True, slots=True)
class _Dispatch:
    slug: str
    url: str
    version_id: str
    finalize_url: str
    pending: dict[str, str]
    skipped: frozenset[str]


def _contains_controls_or_space(value: str) -> bool:
    return any(ord(char) <= 32 or ord(char) == 127 for char in value)


def _validate_upload_url(value: object) -> str:
    """Allow only https Beacon hosts or Cloudflare R2 presigned URL hosts."""

    if not isinstance(value, str) or not value or _contains_controls_or_space(value):
        raise InvalidUploadUrlError("beacon.host returned an unsafe upload URL")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise InvalidUploadUrlError("beacon.host returned an invalid upload URL") from None
    if parts.scheme.lower() != "https":
        raise InvalidUploadUrlError("beacon.host upload URL must use https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InvalidUploadUrlError("beacon.host upload URL must not contain credentials")
    host = (parts.hostname or "").lower()
    if port not in (None, 443):
        raise InvalidUploadUrlError("beacon.host upload URL must use the default https port")
    allowed = (
        host == "beacon.host"
        or host == "r2.cloudflarestorage.com"
        or host.endswith(".r2.cloudflarestorage.com")
    )
    if not allowed or parts.fragment:
        raise InvalidUploadUrlError("beacon.host returned an untrusted upload host")
    return value


def _normalize_finalize_url(value: object) -> str:
    """Validate ``version.finalizeUrl`` and return an absolute beacon.host URL."""

    if not isinstance(value, str) or not value or _contains_controls_or_space(value):
        raise InvalidFinalizeUrlError("beacon.host returned an unsafe finalize URL")
    if "\\" in value:
        raise InvalidFinalizeUrlError("beacon.host returned an unsafe finalize URL")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise InvalidFinalizeUrlError("beacon.host returned an invalid finalize URL") from None
    if parts.query or parts.fragment:
        raise InvalidFinalizeUrlError("beacon.host finalize URL must not contain query or fragment")
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() != "https" or (parts.hostname or "").lower() != "beacon.host":
            raise InvalidFinalizeUrlError("beacon.host finalize URL must stay on beacon.host")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise InvalidFinalizeUrlError("beacon.host finalize URL must not contain credentials")
        if port not in (None, 443):
            raise InvalidFinalizeUrlError(
                "beacon.host finalize URL must use the default https port"
            )
    path = parts.path
    segments = path.split("/")
    if (
        len(segments) != 7
        or segments[0] != ""
        or segments[1] != "v1"
        or segments[2] != "sites"
        or not slug_is_valid(segments[3])
        or segments[4] != "versions"
        or _VERSION_ID.fullmatch(segments[5]) is None
        or segments[6] != "finalize"
    ):
        raise InvalidFinalizeUrlError("beacon.host finalize URL has an unexpected path")
    return f"{BEACON_BASE_URL}{path}"


def _validate_site_url(value: object, slug: str) -> str:
    if not isinstance(value, str) or not value or _contains_controls_or_space(value):
        raise BeaconResponseError("beacon.host returned an invalid site URL")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise BeaconResponseError("beacon.host returned an invalid site URL") from None
    if (
        parts.scheme.lower() != "https"
        or (parts.hostname or "").lower() != f"{slug}.beacon.host"
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
        or port not in (None, 443)
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise BeaconResponseError("beacon.host returned an unexpected site URL")
    return value


def _json_object(body: bytes, context: str) -> dict[str, object]:
    if not body:
        raise BeaconResponseError(f"beacon.host returned an empty {context}")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BeaconResponseError(f"beacon.host returned a non-JSON {context}") from None
    if not isinstance(payload, dict):
        raise BeaconResponseError(f"beacon.host returned a malformed {context}")
    return payload


def _require_mapping(payload: Mapping[str, object], key: str, context: str) -> dict[str, object]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise BeaconResponseError(f"beacon.host {context} is missing {key}")
    return value


def _require_string(payload: Mapping[str, object], key: str, context: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise BeaconResponseError(f"beacon.host {context} is missing {key}")
    return value


def _provider_error_fields(body: bytes) -> tuple[str | None, bool]:
    """Extract only a safe stable code and retry flag; discard error text."""

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, False
    if not isinstance(payload, dict):
        return None, False
    provider_code: str | None = None
    for key in ("code", "error"):
        candidate = payload.get(key)
        if isinstance(candidate, str) and _SAFE_PROVIDER_CODE.fullmatch(candidate):
            provider_code = candidate
            break
    return provider_code, payload.get("retryable") is True


def _http_error(status: int, body: bytes, *, ambiguous: bool) -> BeaconHttpError:
    provider_code, payload_retryable = _provider_error_fields(body)
    retryable = payload_retryable or status in {408, 425, 429, 500, 502, 503, 504}
    message = f"beacon.host request failed with HTTP {status}"
    if provider_code is not None:
        message += f" ({provider_code})"
    return BeaconHttpError(
        message,
        status=status,
        provider_code=provider_code,
        retryable=retryable,
        ambiguous=ambiguous,
    )


class BeaconPublisher:
    """Publish one generated static-site directory to beacon.host."""

    def __init__(
        self,
        config: BeaconConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not config.enabled:
            raise BeaconConfigurationError(
                "Beacon publishing is disabled; enable it explicitly with "
                "SAHAYAK_BEACON_ENABLED=true after configuring the API key"
            )
        if transport is not None and client is not None:
            raise BeaconConfigurationError("transport and client are mutually exclusive")
        self._config = config
        self._transport = transport
        self._client = client

    async def publish(
        self,
        site_dir: str | os.PathLike[str],
        *,
        slug: str | None = None,
        update_existing: bool | None = None,
    ) -> BeaconPublishResult:
        selected_slug = self._resolve_slug(slug)
        selected_update = (
            self._config.update_existing if update_existing is None else update_existing
        )
        if not isinstance(selected_update, bool):
            raise BeaconConfigurationError("update_existing must be true or false")
        if selected_update and not selected_slug:
            raise BeaconConfigurationError(
                "SAHAYAK_BEACON_SLUG: is required when updating an existing site"
            )
        manifest = await asyncio.to_thread(
            build_site_manifest,
            site_dir,
            max_files=self._config.max_files,
            max_site_bytes=self._config.max_site_bytes,
        )
        if self._client is not None:
            return await self._publish_with_client(
                self._client, manifest, selected_slug, selected_update
            )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._config.timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
        ) as client:
            return await self._publish_with_client(client, manifest, selected_slug, selected_update)

    def _resolve_slug(self, slug: str | None) -> str:
        if slug is None:
            return self._config.slug
        if not isinstance(slug, str) or not slug_is_valid(slug.strip()):
            raise InvalidSlugError("Beacon slug must be 3-63 lowercase letters, digits, or hyphens")
        return slug.strip()

    def _api_headers(self, *, content_type: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Beacon-Client": BEACON_CLIENT_ID,
            "Authorization": f"Bearer {self._config.api_key}",
        }
        if content_type is not None:
            headers["Content-Type"] = content_type
        return headers

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        operation: str,
        content: bytes | None = None,
    ) -> tuple[int, bytes]:
        try:
            async with asyncio.timeout(self._config.timeout_seconds):
                async with client.stream(method, url, headers=headers, content=content) as response:
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self._config.max_response_bytes:
                            raise BeaconResponseTooLargeError(
                                f"beacon.host {operation} response exceeded "
                                f"{self._config.max_response_bytes} bytes"
                            )
                        chunks.append(chunk)
                    return response.status_code, b"".join(chunks)
        except BeaconError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise BeaconTimeoutError(
                f"beacon.host {operation} request timed out", retryable=True
            ) from None
        except httpx.HTTPError:
            raise BeaconNetworkError(
                f"beacon.host {operation} request failed", retryable=True
            ) from None
        except Exception:
            # Deliberately discard raw transport/exception text.
            raise BeaconNetworkError(
                f"beacon.host {operation} request failed", retryable=True
            ) from None

    async def _publish_with_client(
        self,
        client: httpx.AsyncClient,
        manifest: SiteManifest,
        slug: str,
        update: bool,
    ) -> BeaconPublishResult:
        updated = False
        if update and slug:
            status, body = await self._request(
                client,
                "GET",
                f"{BEACON_BASE_URL}/v1/sites/{slug}",
                headers=self._api_headers(),
                operation="site_lookup",
            )
            if status == 404:
                create_path = "/v1/sites"
            elif 200 <= status < 300:
                self._parse_existing_site(body, slug)
                create_path = f"/v1/sites/{slug}/versions"
                updated = True
            else:
                raise _http_error(status, body, ambiguous=False)
        else:
            create_path = "/v1/sites"

        payload: dict[str, object] = {"files": manifest.api_files()}
        if create_path == "/v1/sites" and slug:
            payload["slug"] = slug
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        status, body = await self._request(
            client,
            "POST",
            f"{BEACON_BASE_URL}{create_path}",
            headers=self._api_headers(content_type="application/json"),
            content=encoded,
            operation="create_version",
        )
        if not 200 <= status < 300:
            raise _http_error(status, body, ambiguous=status >= 500)
        dispatch = self._parse_create_response(body, manifest, expected_slug=slug)
        skipped_files = len(dispatch.skipped)

        for item in manifest.files:
            if item.path in dispatch.skipped:
                continue
            upload_url = dispatch.pending.get(item.path)
            if upload_url is None:
                raise BeaconResponseError("beacon.host omitted an upload for a manifest file")
            # Presigned storage URLs never receive the API key or client header.
            status, body = await self._request(
                client,
                "PUT",
                upload_url,
                headers={"Content-Type": item.content_type},
                content=item.data,
                operation="upload",
            )
            if not 200 <= status < 300:
                raise _http_error(status, body, ambiguous=False)

        try:
            status, body = await self._request(
                client,
                "POST",
                dispatch.finalize_url,
                headers=self._api_headers(),
                operation="finalize",
            )
        except (BeaconTimeoutError, BeaconNetworkError):
            raise BeaconOutcomeUnknownError(
                "beacon.host finalize outcome is unknown; verify the site before retrying",
                ambiguous=True,
                retryable=False,
            ) from None
        if not 200 <= status < 300:
            error = _http_error(status, body, ambiguous=False)
            if status >= 500 or status == 409:
                raise BeaconOutcomeUnknownError(
                    f"beacon.host finalize outcome is unknown (HTTP {status})",
                    status=status,
                    provider_code=error.provider_code,
                    ambiguous=True,
                    retryable=False,
                )
            raise error
        live_url = self._parse_finalize_response(body, dispatch.slug, dispatch.version_id)
        return BeaconPublishResult(
            url=live_url,
            slug=dispatch.slug,
            version_id=dispatch.version_id,
            file_count=len(manifest.files),
            total_bytes=manifest.total_bytes,
            skipped_files=skipped_files,
            updated=updated,
            manifest_digest=manifest.digest(),
        )

    def _parse_existing_site(self, body: bytes, slug: str) -> None:
        payload = _json_object(body, "site response")
        site = _require_mapping(payload, "site", "site response")
        actual_slug = _require_string(site, "slug", "site response")
        if actual_slug != slug:
            raise BeaconResponseError("beacon.host returned a different site slug")
        _validate_site_url(_require_string(site, "url", "site response"), slug)

    def _parse_create_response(
        self,
        body: bytes,
        manifest: SiteManifest,
        *,
        expected_slug: str,
    ) -> _Dispatch:
        context = "create response"
        payload = _json_object(body, context)
        site = _require_mapping(payload, "site", context)
        version = _require_mapping(payload, "version", context)
        uploads = _require_mapping(payload, "uploads", context)

        slug = _require_string(site, "slug", context)
        if not slug_is_valid(slug):
            raise BeaconResponseError("beacon.host returned an invalid site slug")
        if expected_slug and slug != expected_slug:
            raise BeaconResponseError("beacon.host returned a different site slug")
        site_url = _validate_site_url(_require_string(site, "url", context), slug)
        version_id = _require_string(version, "id", context)
        if _VERSION_ID.fullmatch(version_id) is None:
            raise BeaconResponseError("beacon.host returned an invalid version id")
        finalize_url = _normalize_finalize_url(_require_string(version, "finalizeUrl", context))

        pending_raw = uploads.get("pending")
        skipped_raw = uploads.get("skipped")
        if not isinstance(pending_raw, list) or not isinstance(skipped_raw, list):
            raise BeaconResponseError("beacon.host uploads response is malformed")

        pending: dict[str, str] = {}
        for entry in pending_raw:
            if not isinstance(entry, dict):
                raise BeaconResponseError("beacon.host returned a malformed upload entry")
            path = validate_site_path(_require_string(entry, "path", context))
            if path in pending:
                raise BeaconResponseError("beacon.host returned a duplicate upload path")
            method = entry.get("uploadMethod", "put")
            if method != "put":
                raise BeaconResponseError("beacon.host requested an unsupported upload method")
            upload_url = _validate_upload_url(_require_string(entry, "uploadUrl", context))
            pending[path] = upload_url

        skipped: set[str] = set()
        for entry in skipped_raw:
            if not isinstance(entry, dict):
                raise BeaconResponseError("beacon.host returned a malformed skipped entry")
            path = validate_site_path(_require_string(entry, "path", context))
            if path in skipped:
                raise BeaconResponseError("beacon.host returned a duplicate skipped path")
            skipped.add(path)

        expected_paths = manifest.paths()
        assigned = set(pending) | skipped
        if set(pending) & skipped or assigned != expected_paths:
            raise BeaconResponseError("beacon.host upload assignment does not match the manifest")
        return _Dispatch(
            slug=slug,
            url=site_url,
            version_id=version_id,
            finalize_url=finalize_url,
            pending=pending,
            skipped=frozenset(skipped),
        )

    def _parse_finalize_response(self, body: bytes, slug: str, version_id: str) -> str:
        context = "finalize response"
        payload = _json_object(body, context)
        site = _require_mapping(payload, "site", context)
        version = _require_mapping(payload, "version", context)
        actual_slug = _require_string(site, "slug", context)
        if actual_slug != slug:
            raise BeaconResponseError("beacon.host returned a different site slug")
        site_url = _validate_site_url(_require_string(site, "url", context), slug)
        actual_version = version.get("id")
        if actual_version is not None and actual_version != version_id:
            raise BeaconResponseError("beacon.host finalized a different version")
        status = version.get("status")
        if status is not None and status != "live":
            raise BeaconResponseError("beacon.host finalized version is not live")
        return site_url


async def publish_generated_site(
    site_dir: str | os.PathLike[str],
    *,
    config: BeaconConfig | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    slug: str | None = None,
    update_existing: bool | None = None,
) -> BeaconPublishResult | None:
    """Publish a generated site directory, or return ``None`` while disabled.

    Disabled mode performs no environment read unless ``config`` is omitted
    (configuration loading is allowed), no local file read, and no network
    request. When enabled, failures raise :class:`BeaconError` with safe
    structured fields; callers log ``safe_log_fields(exc)`` only.
    """

    selected = config if config is not None else BeaconConfig.from_env()
    if not selected.enabled:
        return None
    publisher = BeaconPublisher(selected, transport=transport, client=client)
    return await publisher.publish(site_dir, slug=slug, update_existing=update_existing)


__all__ = [
    "BeaconPublishResult",
    "BeaconPublisher",
    "publish_generated_site",
    "safe_log_fields",
]
