"""Optional public static-site publishing onto the existing private R2 bucket.

This module deliberately reuses the accepted Phase 06 R2 layer instead of
reimplementing object storage: uploads go through :class:`R2ArtifactStore` and
:class:`ObjectTransport` (integrity checks, bounded sizes, retries, ambiguous
outcome handling, idempotent deterministic keys). Only the static-site-specific
policy lives here:

* conservative ASCII relative paths with an explicit content-type allowlist;
* no symlinks, hidden files, or unsupported extensions;
* bounded file/total/count/manifest sizes;
* a deterministic manifest uploaded *last*, so partial uploads are never
  advertised or served;
* the public prefix must not overlap the private artifact prefix.

The companion Cloudflare Worker (``deploy/cloud/cloudflare/public-site-gateway``)
reads only manifest-listed objects under this site's ``files/`` prefix from the
private bucket binding. No bucket credentials are stored in the Worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import structlog

from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import (
    ArtifactIntegrityError,
    ArtifactTooLargeError,
    InvalidArtifactPathError,
    StorageUnavailableError,
    UploadOutcomeUnknownError,
)
from core.cloud.keys import validate_object_key, validate_prefix
from core.cloud.s3_transport import create_boto3_transport
from core.cloud.store import R2ArtifactStore, Sleep, normalize_sha256
from core.cloud.transport import ObjectInfo, ObjectTransport, ObjectTransportError
from core.cloudflare.config import CloudflarePublishConfig
from core.cloudflare.errors import CloudflareConfigurationError, PublicSitePublishError

PUBLIC_MANIFEST_SCHEMA = "sahayak.cloudflare-public-site.v1"
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 512 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_PUBLIC_PATH_BYTES = 512
_PUBLIC_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

log = structlog.get_logger("core.cloudflare.publish")

# Explicit allowlist: unknown extensions are rejected rather than served as
# opaque binaries. Keep this map in sync with worker.mjs ALLOWED_TYPES.
CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".txt": "text/plain",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".pdf": "application/pdf",
}
ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(CONTENT_TYPES.values())


@dataclass(frozen=True, slots=True)
class PublicSiteFile:
    """One validated local file ready to upload."""

    path: str
    url_path: str
    local_path: Path
    size: int
    sha256: str
    content_type: str


@dataclass(frozen=True, slots=True)
class UploadedPublicFile:
    path: str
    url_path: str
    object_key: str
    size: int
    sha256: str
    content_type: str
    already_present: bool


@dataclass(frozen=True, slots=True)
class PublishSiteResult:
    site: str
    manifest_key: str
    manifest_sha256: str
    manifest_already_present: bool
    files: tuple[UploadedPublicFile, ...]
    total_bytes: int

    @property
    def uploaded_files(self) -> int:
        return sum(1 for item in self.files if not item.already_present)

    @property
    def index_html_present(self) -> bool:
        return any(item.path == "index.html" for item in self.files)


def validate_public_path(relative_path: str) -> str:
    """Validate a portable ASCII relative path used as both key suffix and URL."""

    if not isinstance(relative_path, str) or not relative_path:
        raise InvalidArtifactPathError("public path must not be empty")
    if len(relative_path.encode("utf-8", errors="strict")) > _MAX_PUBLIC_PATH_BYTES:
        raise InvalidArtifactPathError("public path is too long")
    if relative_path.startswith("/") or relative_path.endswith("/") or "//" in relative_path:
        raise InvalidArtifactPathError("public path must not contain empty segments")
    if "\\" in relative_path or any(ord(char) < 32 or ord(char) == 127 for char in relative_path):
        raise InvalidArtifactPathError("public path contains forbidden characters")
    for segment in relative_path.split("/"):
        if not _PUBLIC_SEGMENT.fullmatch(segment) or ".." in segment or segment.endswith("."):
            raise InvalidArtifactPathError(
                "public path segments must be ASCII letters, digits, '.', '_', or '-'"
            )
    return relative_path


def content_type_for_path(relative_path: str) -> str:
    """Return the allowlisted media type for a relative public path."""

    suffix = Path(relative_path).suffix.lower()
    content_type = CONTENT_TYPES.get(suffix)
    if content_type is None:
        raise PublicSitePublishError(
            "public site contains a file type that is not allowed for publication",
            code="unsupported_file_type",
        )
    return content_type


def site_prefix(prefix: str, site: str) -> str:
    """Validate and return ``<prefix>/sites/<site>``."""

    valid_prefix = validate_prefix(prefix)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", site):
        raise CloudflareConfigurationError(
            "invalid Cloudflare public-site configuration (SAHAYAK_CF_PUBLISH_SITE)"
        )
    return validate_object_key(f"{valid_prefix}/sites/{site}")


def manifest_key_for_site(prefix: str, site: str) -> str:
    return validate_object_key(f"{site_prefix(prefix, site)}/{MANIFEST_NAME}")


def public_file_key(prefix: str, site: str, relative_path: str, sha256: str) -> str:
    """Content-addressed immutable file key under ``<site>/files/``.

    The accepted R2 store intentionally rejects overwriting a key with different
    content. Including the content digest gives every changed file a new key
    while keeping repeated publishes idempotent. The mutable site manifest
    points at the current key for each public URL path.
    """

    validated = validate_public_path(relative_path)
    try:
        digest = normalize_sha256(sha256)
    except ValueError:
        raise PublicSitePublishError(
            "public file sha256 is invalid", code="invalid_digest"
        ) from None
    return validate_object_key(f"{site_prefix(prefix, site)}/files/{digest[:24]}/{validated}")


def _prefixes_overlap(first: str, second: str) -> bool:
    return first == second or first.startswith(f"{second}/") or second.startswith(f"{first}/")


def _hash_local_file(path: Path, max_bytes: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ArtifactTooLargeError(
                        f"public file exceeds the configured limit of {max_bytes} bytes"
                    )
                digest.update(chunk)
    except OSError:
        raise PublicSitePublishError(
            "local public site file could not be read", code="site_unavailable"
        ) from None
    return total, digest.hexdigest()


def scan_site_directory(
    root: str | Path, config: CloudflarePublishConfig
) -> tuple[PublicSiteFile, ...]:
    """Preflight a local directory without uploading anything.

    Rejects symlinks, hidden entries, unsupported extensions, case-insensitive
    path collisions, and any file/total/count limit breach before any network
    call is made.
    """

    raw_root = Path(root)
    try:
        if not raw_root.exists():
            raise PublicSitePublishError(
                "public site directory does not exist", code="site_unavailable"
            )
        if raw_root.is_symlink() or raw_root.is_junction() or not raw_root.is_dir():
            raise PublicSitePublishError(
                "public site path must be a real directory (not a symlink, junction, or file)",
                code="site_unavailable",
            )
        resolved_root = raw_root.resolve(strict=True)
    except OSError:
        raise PublicSitePublishError(
            "public site directory is unavailable", code="site_unavailable"
        ) from None

    files: list[PublicSiteFile] = []
    seen_paths: dict[str, str] = {}
    total_bytes = 0
    stack: list[tuple[tuple[str, ...], Path]] = [((), resolved_root)]
    while stack:
        relative_parts, directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
        except OSError:
            raise PublicSitePublishError(
                "public site directory could not be listed", code="site_unavailable"
            ) from None
        child_directories: list[tuple[tuple[str, ...], Path]] = []
        for entry in entries:
            name = entry.name
            if not name or name.startswith("."):
                raise InvalidArtifactPathError(
                    "public site must not contain hidden files or directories"
                )
            if entry.is_symlink() or entry.is_junction():
                raise InvalidArtifactPathError(
                    "public site must not contain symbolic links or junctions"
                )
            path_parts = (*relative_parts, name)
            relative_path = validate_public_path("/".join(path_parts))
            if entry.is_dir():
                child_directories.append((path_parts, entry))
                continue
            if not entry.is_file():
                raise InvalidArtifactPathError(
                    "public site may contain only regular files and directories"
                )
            lowered = relative_path.lower()
            if lowered in seen_paths:
                raise PublicSitePublishError(
                    "public site contains paths that differ only by letter case",
                    code="path_collision",
                )
            seen_paths[lowered] = relative_path
            content_type = content_type_for_path(relative_path)
            if len(files) + 1 > config.max_files:
                raise PublicSitePublishError(
                    f"public site exceeds the configured limit of {config.max_files} files",
                    code="limit_exceeded",
                )
            size, digest = _hash_local_file(entry, config.max_file_bytes)
            # Validate the full destination key (including key-length limit)
            # during preflight, before any upload can begin.
            public_file_key(config.prefix, config.site, relative_path, digest)
            total_bytes += size
            if total_bytes > config.max_total_bytes:
                raise ArtifactTooLargeError(
                    f"public site exceeds the configured total limit of "
                    f"{config.max_total_bytes} bytes"
                )
            files.append(
                PublicSiteFile(
                    path=relative_path,
                    url_path=f"/{relative_path}",
                    local_path=entry,
                    size=size,
                    sha256=digest,
                    content_type=content_type,
                )
            )
        stack.extend(reversed(child_directories))

    if not files:
        raise PublicSitePublishError(
            "public site directory contains no publishable files", code="site_empty"
        )
    files.sort(key=lambda item: item.path)
    return tuple(files)


def _read_verified_file(file: PublicSiteFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    digest = hashlib.sha256()
    total = 0
    try:
        with file.local_path.open("rb") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ArtifactTooLargeError(
                        f"public file exceeds the configured limit of {max_bytes} bytes"
                    )
                chunks.append(chunk)
                digest.update(chunk)
    except OSError:
        raise PublicSitePublishError(
            "local public site file could not be read before upload",
            code="site_unavailable",
        ) from None
    if total != file.size or digest.hexdigest() != file.sha256:
        raise ArtifactIntegrityError(
            "local public site file changed after the publish preflight scan"
        )
    return b"".join(chunks)


def _build_manifest(
    config: CloudflarePublishConfig, files: tuple[PublicSiteFile, ...]
) -> tuple[dict[str, object], bytes]:
    entries: list[dict[str, object]] = []
    for file in files:
        entries.append(
            {
                "path": file.url_path,
                "key": public_file_key(config.prefix, config.site, file.path, file.sha256),
                "size": file.size,
                "sha256": file.sha256,
                "content_type": file.content_type,
            }
        )
    manifest: dict[str, object] = {
        "schema": PUBLIC_MANIFEST_SCHEMA,
        "site": config.site,
        "files": entries,
    }
    raw = json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(raw) > MAX_MANIFEST_BYTES:
        raise PublicSitePublishError(
            f"public site manifest exceeds the limit of {MAX_MANIFEST_BYTES} bytes",
            code="manifest_too_large",
        )
    return manifest, raw


def _resolve_store(
    *,
    r2_config: R2ArtifactConfig | None,
    transport: ObjectTransport | None,
    store: R2ArtifactStore | None,
    sleep: Sleep | None,
) -> tuple[R2ArtifactStore, R2ArtifactConfig, ObjectTransport]:
    if store is not None:
        if not store.enabled:
            raise CloudflareConfigurationError(
                "R2 artifact storage is disabled; public site publishing uses the private R2 bucket"
            )
        effective_config = r2_config if r2_config is not None else store.config
        actual_transport = (
            transport if transport is not None else getattr(store, "_transport", None)
        )
        if actual_transport is None:
            raise CloudflareConfigurationError(
                "an object transport is required to update the public site manifest"
            )
        return store, effective_config, actual_transport
    selected = r2_config if r2_config is not None else R2ArtifactConfig.from_env()
    if not selected.enabled:
        raise CloudflareConfigurationError(
            "R2 artifact storage is disabled; public site publishing uses the private R2 bucket"
        )
    actual_transport = transport if transport is not None else create_boto3_transport(selected)
    return R2ArtifactStore(selected, actual_transport, sleep=sleep), selected, actual_transport


async def _put_mutable_manifest(
    transport: ObjectTransport,
    r2_config: R2ArtifactConfig,
    key: str,
    data: bytes,
    *,
    sha256: str,
    sleep: Sleep | None,
) -> bool:
    """Insert or replace the small mutable site manifest with verification.

    Unlike immutable artifact keys, the manifest is allowed to change content
    on a new publication. It is still written with the same safe retry and
    ambiguous-outcome semantics as the R2 store: a matching existing object is
    accepted as already present; retries verify via HEAD; a final ambiguous
    write is never reported as success. Returns True when already present.
    """

    key = validate_object_key(key)
    if len(data) > MAX_MANIFEST_BYTES:
        raise PublicSitePublishError(
            f"public site manifest exceeds the limit of {MAX_MANIFEST_BYTES} bytes",
            code="manifest_too_large",
        )
    if len(data) > r2_config.max_artifact_bytes:
        raise ArtifactTooLargeError(
            "public site manifest exceeds the configured R2 artifact size limit"
        )
    wait: Sleep = sleep if sleep is not None else asyncio.sleep
    ambiguous_any = False
    for attempt in range(1, r2_config.max_attempts + 1):
        put_landed = False
        try:
            info = await _manifest_head(transport, r2_config.bucket, key)
            if (
                info is not None
                and info.size == len(data)
                and isinstance(info.sha256, str)
                and info.sha256.strip().lower() == sha256
            ):
                return True
            await _manifest_put(transport, r2_config.bucket, key, data, sha256)
            put_landed = True
            verified = await _manifest_head(transport, r2_config.bucket, key)
            if verified is None:
                raise ObjectTransportError("verification_missing", retryable=True, ambiguous=True)
            if (
                verified.size != len(data)
                or not isinstance(verified.sha256, str)
                or verified.sha256.strip().lower() != sha256
            ):
                raise ArtifactIntegrityError(
                    "uploaded public site manifest did not match the local bytes"
                )
            return False
        except ArtifactIntegrityError:
            raise
        except ObjectTransportError as exc:
            if exc.ambiguous or put_landed:
                ambiguous_any = True
            if exc.retryable and attempt < r2_config.max_attempts:
                delay = min(
                    r2_config.retry_backoff_seconds * (2 ** (attempt - 1)),
                    30.0,
                )
                log.warning(
                    "cloudflare_publish.retry_scheduled",
                    operation="manifest_put",
                    key=key,
                    attempt=attempt,
                    max_attempts=r2_config.max_attempts,
                    transport_code=exc.code,
                    ambiguous=ambiguous_any or exc.ambiguous,
                    delay_seconds=delay,
                )
                if delay > 0:
                    await wait(delay)
                continue
            log.error(
                "cloudflare_publish.manifest_failed",
                operation="manifest_put",
                key=key,
                attempts=attempt,
                transport_code=exc.code,
                retryable=exc.retryable,
                ambiguous=ambiguous_any,
            )
            if ambiguous_any:
                raise UploadOutcomeUnknownError(
                    "public site manifest upload outcome is unknown; retrying the same "
                    "publication is idempotent",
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
    raise StorageUnavailableError(  # pragma: no cover - loop always returns/raises
        "object storage request failed",
        attempts=r2_config.max_attempts,
    )


def _wrap_unexpected_transport_error(exc: Exception, *, ambiguous: bool) -> ObjectTransportError:
    """Map an unclassified transport exception to a safe retry decision.

    Real adapters normally raise :class:`ObjectTransportError` directly, but a
    raw timeout/connection/OS error from an injected transport must still be
    treated as temporary so the bounded HEAD-verify loop can recover. Unknown
    programming errors remain non-retryable and are never echoed.
    """

    if isinstance(exc, OSError):
        return ObjectTransportError("network_error", retryable=True, ambiguous=ambiguous)
    return ObjectTransportError("transport_error", retryable=False, ambiguous=ambiguous)


async def _manifest_head(transport: ObjectTransport, bucket: str, key: str) -> ObjectInfo | None:
    try:
        info = await transport.head(bucket, key)
    except ObjectTransportError:
        raise
    except Exception as exc:
        raise _wrap_unexpected_transport_error(exc, ambiguous=False) from None
    if info is not None and (
        isinstance(info.size, bool)
        or not isinstance(info.size, int)
        or info.size < 0
        or (info.sha256 is not None and not isinstance(info.sha256, str))
    ):
        raise ObjectTransportError("invalid_response", retryable=False)
    return info


async def _manifest_put(
    transport: ObjectTransport,
    bucket: str,
    key: str,
    data: bytes,
    sha256: str,
) -> None:
    try:
        await transport.put(
            bucket,
            key,
            data,
            content_type="application/json",
            sha256=sha256,
        )
    except ObjectTransportError:
        raise
    except Exception as exc:
        # The write may have landed before an unexpected transport failure;
        # transient OS/network errors are retried with HEAD verification.
        raise _wrap_unexpected_transport_error(exc, ambiguous=True) from None


async def publish_public_site(
    site_dir: str | Path,
    *,
    config: CloudflarePublishConfig | None = None,
    r2_config: R2ArtifactConfig | None = None,
    transport: ObjectTransport | None = None,
    store: R2ArtifactStore | None = None,
    sleep: Sleep | None = None,
) -> PublishSiteResult | None:
    """Publish one static directory to the private R2 bucket, or return None.

    Disabled mode returns ``None`` before reading the site directory, reading
    R2 credentials, importing boto3, or touching any transport. When enabled,
    all files upload with integrity verification first; the deterministic
    manifest is uploaded last. Failures raise a safe ``CloudArtifactError``;
    retrying is idempotent.
    """

    selected_publish = config if config is not None else CloudflarePublishConfig.from_env()
    if not selected_publish.enabled:
        return None

    actual_store, effective_r2, actual_transport = _resolve_store(
        r2_config=r2_config, transport=transport, store=store, sleep=sleep
    )
    if _prefixes_overlap(selected_publish.prefix, effective_r2.prefix):
        raise CloudflareConfigurationError(
            "SAHAYAK_CF_PUBLISH_PREFIX must not overlap SAHAYAK_R2_PREFIX; "
            "public files must live outside the private artifact prefix"
        )
    if selected_publish.max_file_bytes > effective_r2.max_artifact_bytes:
        raise CloudflareConfigurationError(
            "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES must not exceed SAHAYAK_R2_MAX_ARTIFACT_BYTES"
        )

    scanned = scan_site_directory(site_dir, selected_publish)
    uploaded: list[UploadedPublicFile] = []
    total_bytes = 0
    for file in scanned:
        data = _read_verified_file(file, selected_publish.max_file_bytes)
        key = public_file_key(
            selected_publish.prefix, selected_publish.site, file.path, file.sha256
        )
        put_result = await actual_store.put_object(
            key,
            data,
            content_type=file.content_type,
            sha256=file.sha256,
        )
        uploaded.append(
            UploadedPublicFile(
                path=file.path,
                url_path=file.url_path,
                object_key=key,
                size=file.size,
                sha256=file.sha256,
                content_type=file.content_type,
                already_present=put_result.already_present,
            )
        )
        total_bytes += file.size

    _manifest, raw_manifest = _build_manifest(selected_publish, scanned)
    manifest_sha256 = hashlib.sha256(raw_manifest).hexdigest()
    manifest_key = manifest_key_for_site(selected_publish.prefix, selected_publish.site)
    manifest_already_present = await _put_mutable_manifest(
        actual_transport,
        effective_r2,
        manifest_key,
        raw_manifest,
        sha256=manifest_sha256,
        sleep=sleep,
    )
    return PublishSiteResult(
        site=selected_publish.site,
        manifest_key=manifest_key,
        manifest_sha256=manifest_sha256,
        manifest_already_present=manifest_already_present,
        files=tuple(uploaded),
        total_bytes=total_bytes,
    )


__all__ = [
    "ALLOWED_CONTENT_TYPES",
    "CONTENT_TYPES",
    "MANIFEST_NAME",
    "MAX_MANIFEST_BYTES",
    "PUBLIC_MANIFEST_SCHEMA",
    "PublicSiteFile",
    "PublishSiteResult",
    "UploadedPublicFile",
    "content_type_for_path",
    "manifest_key_for_site",
    "public_file_key",
    "publish_public_site",
    "scan_site_directory",
    "site_prefix",
    "validate_public_path",
]
