"""Autonomous Beacon publishing for generated static websites in agent tasks.

The task flow passes the runner manifest's absolute artifact paths here.  Only
safe generated-site artifacts located inside the task directory are copied
into a disposable staging directory; evidence/session/manifest/credential/log
files are never published.  Beacon stays disabled unless explicitly enabled
with a valid ``chk_...`` key, and a disabled configuration performs no site
file reads or network calls.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from core.publishing.beacon import (
    BeaconConfig,
    BeaconError,
    BeaconPublishResult,
    InvalidManifestError,
    InvalidSlugError,
    SiteTooLargeError,
    TooManyFilesError,
    publish_generated_site,
    slug_is_valid,
    validate_site_path,
)

BEACON_ENABLED_ENV = "SAHAYAK_BEACON_ENABLED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_DERIVED_SLUG_PREFIX = "sahayak-site-"

_EXCLUDED_DIR_SEGMENTS = frozenset(
    {
        "evidence",
        "session",
        "sessions",
        "logs",
        "log",
        "credential",
        "credentials",
        "secret",
        "secrets",
        ".git",
        ".beacon",
        "__pycache__",
        ".ssh",
        ".aws",
        ".gnupg",
    }
)
_EXCLUDED_PREFIXES = (
    "manifest",
    "evidence",
    "session",
    "sessions",
    "credential",
    "credentials",
    "secret",
    "secrets",
    "log",
    "logs",
    "token",
)
_EXCLUDED_FILENAMES = frozenset(
    {
        ".netrc",
        "id_rsa",
        "id_ed25519",
        "token",
        "token.txt",
        "token.json",
        "api_key",
        "api_key.txt",
        "apikey.txt",
        "private_key",
        "private_key.pem",
    }
)
_EXCLUDED_SUFFIXES = (
    ".log",
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".token",
    ".secret",
    ".credentials",
)
_HEX_DIGITS = frozenset("0123456789abcdef")


class SiteArtifactError(BeaconError):
    """Unsafe or inconsistent task artifact prevented website publishing."""

    default_code = "unsafe_artifact"


class TaskArtifact(Protocol):
    """Minimal manifest artifact shape needed for site staging."""

    path: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _ArtifactFile:
    relative: str
    source: Path
    size: int
    sha256: str


def beacon_requested_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether Beacon is explicitly enabled in the process environment."""

    source = os.environ if environ is None else environ
    return source.get(BEACON_ENABLED_ENV, "").strip().lower() in _TRUE_VALUES


def derive_site_slug(task_slug: str, configured_slug: str = "") -> str:
    """Use the explicit configured slug when present, else derive a stable unique one."""

    if configured_slug:
        candidate = configured_slug.strip() if isinstance(configured_slug, str) else ""
        if not slug_is_valid(candidate):
            raise InvalidSlugError("Beacon slug must be 3-63 lowercase letters, digits, or hyphens")
        return candidate
    if not isinstance(task_slug, str) or not task_slug.strip():
        raise InvalidSlugError("task slug is required to derive a Beacon site slug")
    digest = hashlib.sha256(task_slug.strip().encode("utf-8")).hexdigest()[:12]
    candidate = f"{_DERIVED_SLUG_PREFIX}{digest}"
    if not slug_is_valid(candidate):
        raise InvalidSlugError("derived Beacon slug is invalid")
    return candidate


def _matches_reserved_prefix(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith((prefix + ".", prefix + "-", prefix + "_"))


def _sensitive_filename(name: str) -> bool:
    if name == ".env" or name.startswith(".env."):
        return True
    if name in _EXCLUDED_FILENAMES:
        return True
    if name.endswith(_EXCLUDED_SUFFIXES):
        return True
    return any(_matches_reserved_prefix(name, prefix) for prefix in _EXCLUDED_PREFIXES)


def is_safe_site_relpath(relpath: str) -> bool:
    """Return whether a site-relative path is safe and not sensitive/log material."""

    if not isinstance(relpath, str) or not relpath:
        return False
    try:
        validate_site_path(relpath)
    except InvalidManifestError:
        return False
    segments = relpath.split("/")
    lowered = [segment.casefold() for segment in segments]
    if any(segment in _EXCLUDED_DIR_SEGMENTS for segment in lowered):
        return False
    name = lowered[-1]
    if _sensitive_filename(name):
        return False
    trimmed = name.lstrip(".")
    return not (trimmed != name and _sensitive_filename(trimmed))


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(callable(is_junction) and is_junction())
    except OSError:
        return True


def _collect_task_artifacts(
    task_dir: Path, artifacts: Sequence[TaskArtifact]
) -> list[_ArtifactFile]:
    """Collect only regular, non-link artifacts lexically and physically inside task_dir."""

    try:
        if _is_link(task_dir):
            raise SiteArtifactError("task directory must not be a link")
        task_root = task_dir.resolve(strict=True)
    except SiteArtifactError:
        raise
    except OSError:
        return []
    if not task_root.is_dir():
        return []

    collected: dict[str, _ArtifactFile] = {}
    for artifact in artifacts:
        raw_path = Path(artifact.path)
        if not raw_path.is_absolute():
            continue
        normalized = Path(os.path.normpath(str(raw_path)))
        try:
            lexical = normalized.relative_to(task_root)
            lexically_inside = True
        except ValueError:
            lexical = None
            lexically_inside = False

        if not lexically_inside or lexical is None:
            continue
        current = task_root
        for part in lexical.parts:
            current = current / part
            if _is_link(current):
                raise SiteArtifactError("site artifact path must not traverse links")
        if _is_link(raw_path):
            raise SiteArtifactError("site artifact path must not be a link")

        try:
            resolved = raw_path.resolve(strict=True)
        except OSError:
            raise SiteArtifactError("site artifact is unavailable") from None
        try:
            relative_path = resolved.relative_to(task_root)
        except ValueError:
            raise SiteArtifactError("site artifact path escapes the task directory") from None
        if relative_path == Path(".") or not resolved.is_file():
            continue

        relative = relative_path.as_posix()
        if relative in collected:
            continue
        if not isinstance(artifact.size, int) or isinstance(artifact.size, bool):
            raise InvalidManifestError("site artifact size is invalid")
        collected[relative] = _ArtifactFile(
            relative=relative,
            source=resolved,
            size=artifact.size,
            sha256=str(artifact.sha256),
        )
    return list(collected.values())


def _select_site_root(entries: Sequence[_ArtifactFile]) -> str | None:
    roots: set[str] = set()
    for entry in entries:
        relative = entry.relative
        if not is_safe_site_relpath(relative):
            continue
        if relative == "index.html":
            roots.add("")
        elif relative.endswith("/index.html"):
            roots.add(relative[: -len("/index.html")])
    if not roots:
        return None
    return min(
        roots,
        key=lambda root: (0 if root == "" else root.count("/") + 1, root),
    )


def _stage_site(
    task_dir: Path,
    artifacts: Sequence[TaskArtifact],
    config: BeaconConfig,
    staging_root: Path,
) -> bool:
    entries = _collect_task_artifacts(task_dir, artifacts)
    site_root = _select_site_root(entries)
    if site_root is None:
        return False

    prefix = "" if site_root == "" else site_root + "/"
    selected: list[tuple[str, _ArtifactFile]] = []
    seen: dict[str, str] = {}
    total_bytes = 0
    for entry in entries:
        if prefix and not entry.relative.startswith(prefix):
            continue
        site_relative = entry.relative[len(prefix) :]
        if not is_safe_site_relpath(site_relative):
            continue
        validate_site_path(site_relative)
        folded = site_relative.casefold()
        if folded in seen:
            raise InvalidManifestError("site artifact paths collide case-insensitively")
        seen[folded] = site_relative
        if len(selected) >= config.max_files:
            raise TooManyFilesError(f"site has more than {config.max_files} files")
        if entry.size < 0 or entry.size > config.max_site_bytes:
            raise SiteTooLargeError(f"site exceeds the {config.max_site_bytes}-byte limit")
        if total_bytes + entry.size > config.max_site_bytes:
            raise SiteTooLargeError(f"site exceeds the {config.max_site_bytes}-byte limit")
        total_bytes += entry.size
        selected.append((site_relative, entry))

    if "index.html" not in seen:
        return False

    staging_base = staging_root.resolve()
    for site_relative, entry in selected:
        try:
            with entry.source.open("rb") as handle:
                data = handle.read(config.max_site_bytes + 1)
        except OSError:
            raise InvalidManifestError("site artifact is not readable") from None
        if len(data) > config.max_site_bytes:
            raise SiteTooLargeError(f"site exceeds the {config.max_site_bytes}-byte limit")
        if len(data) != entry.size:
            raise InvalidManifestError("site artifact changed while staging")
        expected = entry.sha256.strip().lower()
        if expected.startswith("sha256:"):
            expected = expected[7:]
        if len(expected) != 64 or not all(char in _HEX_DIGITS for char in expected):
            raise InvalidManifestError("site artifact sha256 is invalid")
        if hashlib.sha256(data).hexdigest() != expected:
            raise InvalidManifestError("site artifact integrity check failed")
        destination = staging_root / Path(*site_relative.split("/"))
        if not destination.resolve().is_relative_to(staging_base):
            raise SiteArtifactError("staged path escapes the staging directory")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return True


async def publish_task_site(
    *,
    task_dir: str | os.PathLike[str],
    artifacts: Sequence[TaskArtifact],
    task_slug: str,
    config: BeaconConfig | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> BeaconPublishResult | None:
    """Publish a successful task's generated static site to Beacon, if present.

    Returns ``None`` when Beacon is disabled, configuration is not explicitly
    enabled, or the task artifacts do not contain a generated site (root
    ``index.html``).  Publishing failures raise :class:`BeaconError` (or
    :class:`SiteArtifactError`) with safe structured fields for the caller.
    """

    if config is None:
        if not beacon_requested_from_env():
            return None
        config = BeaconConfig.from_env()
    if not config.enabled:
        return None

    selected_slug = derive_site_slug(task_slug, config.slug)
    with tempfile.TemporaryDirectory(prefix="sahayak-beacon-site-") as temporary:
        staging = Path(temporary)
        staged = _stage_site(Path(task_dir), artifacts, config, staging)
        if not staged:
            return None
        return await publish_generated_site(
            staging,
            config=config,
            transport=transport,
            client=client,
            slug=selected_slug,
        )


__all__ = [
    "BEACON_ENABLED_ENV",
    "SiteArtifactError",
    "beacon_requested_from_env",
    "derive_site_slug",
    "is_safe_site_relpath",
    "publish_task_site",
]
