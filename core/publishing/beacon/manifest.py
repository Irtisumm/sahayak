"""Deterministic generated-site manifest validation for Beacon publishing.

Only files inside the explicitly supplied generated-site directory are read.
The manifest is built by walking that directory without following links,
validating every relative path, hashing the exact bytes once, and then sending
those same in-memory bytes during upload. Symlinks, junctions, traversal,
case-insensitive path collisions, Windows-reserved names, oversized sites, and
missing root ``index.html`` are refused before any network request.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from core.publishing.beacon.errors import (
    InvalidManifestError,
    InvalidSiteDirectoryError,
    SiteTooLargeError,
    TooManyFilesError,
)

MAX_PATH_LENGTH = 1024
MAX_SEGMENT_LENGTH = 255
EXCLUDED_TOP_LEVEL = frozenset({".git", ".beacon"})

_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)
_FORBIDDEN_CHARACTERS = frozenset('\\:*?"<>|#%')

# Explicit, host-independent extension map. ``mimetypes`` reads host registry
# data on Windows and is therefore not deterministic across machines.
_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".wasm": "application/wasm",
    ".zip": "application/zip",
    ".gz": "application/gzip",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


def content_type_for(path: str) -> str:
    """Return a deterministic Content-Type for a validated site path."""

    lower = path.lower()
    for suffix, content_type in _CONTENT_TYPES.items():
        if lower.endswith(suffix):
            return content_type
    return "application/octet-stream"


def validate_site_path(path: str) -> str:
    """Validate one site-relative POSIX path and return it unchanged."""

    if not isinstance(path, str) or not path:
        raise InvalidManifestError("site file path must be a non-empty string")
    if len(path) > MAX_PATH_LENGTH:
        raise InvalidManifestError("site file path is too long")
    if path != unicodedata.normalize("NFC", path):
        raise InvalidManifestError("site file path must use Unicode NFC normalization")
    if path.startswith("/") or path.endswith("/"):
        raise InvalidManifestError("site file path must be relative without leading/trailing slash")
    segments = path.split("/")
    for segment in segments:
        if not segment:
            raise InvalidManifestError("site file path must not contain empty segments")
        if segment in {".", ".."}:
            raise InvalidManifestError("site file path must not contain traversal segments")
        if len(segment) > MAX_SEGMENT_LENGTH:
            raise InvalidManifestError("site file path segment is too long")
        if segment.endswith(" ") or segment.endswith("."):
            raise InvalidManifestError("site file path segments must not end in space or dot")
        if any(
            ord(char) < 32 or ord(char) == 127 or char in _FORBIDDEN_CHARACTERS for char in segment
        ):
            raise InvalidManifestError("site file path contains forbidden characters")
        if not all(char.isprintable() for char in segment):
            raise InvalidManifestError("site file path contains non-printable characters")
        stem = segment.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            raise InvalidManifestError("site file path contains a reserved device name")
    return path


@dataclass(frozen=True, slots=True)
class SiteFile:
    """One validated generated-site file and its exact bytes."""

    path: str
    size: int
    content_type: str
    hash: str
    data: bytes = field(repr=False, compare=False)

    def api_entry(self) -> dict[str, object]:
        """Beacon manifest entry (``ManifestFile`` schema)."""

        return {
            "path": self.path,
            "size": self.size,
            "contentType": self.content_type,
            "hash": self.hash,
        }


@dataclass(frozen=True, slots=True)
class SiteManifest:
    """Deterministically ordered manifest for one generated site directory."""

    root: Path
    files: tuple[SiteFile, ...]
    total_bytes: int

    def api_files(self) -> list[dict[str, object]]:
        return [item.api_entry() for item in self.files]

    def paths(self) -> frozenset[str]:
        return frozenset(item.path for item in self.files)

    def digest(self) -> str:
        """SHA-256 of the canonical manifest JSON (paths, sizes, types, hashes)."""

        canonical = json.dumps(
            self.api_files(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class _Entry:
    relative_path: str
    absolute_path: Path
    size: int


def _is_link_or_junction(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _collect_entries(
    directory: Path,
    *,
    prefix: tuple[str, ...],
    is_root: bool,
    entries: list[_Entry],
    seen: dict[str, str],
    totals: list[int],
    max_files: int,
    max_site_bytes: int,
) -> None:
    try:
        with os.scandir(directory) as iterator:
            children = sorted(iterator, key=lambda item: item.name)
    except OSError:
        raise InvalidManifestError("site directory is not readable") from None

    for child in children:
        if is_root and child.name in EXCLUDED_TOP_LEVEL:
            continue
        if _is_link_or_junction(child):
            # Relative path only; never echo the host's absolute directory.
            relative = "/".join((*prefix, child.name))
            raise InvalidManifestError(f"site directory contains a link: {relative}")
        try:
            info = child.stat(follow_symlinks=False)
        except OSError:
            raise InvalidManifestError("site directory entry is not readable") from None
        mode = info.st_mode
        if stat.S_ISDIR(mode):
            _collect_entries(
                Path(child.path),
                prefix=(*prefix, child.name),
                is_root=False,
                entries=entries,
                seen=seen,
                totals=totals,
                max_files=max_files,
                max_site_bytes=max_site_bytes,
            )
            continue
        if not stat.S_ISREG(mode):
            raise InvalidManifestError(
                "site directory must contain only regular files and directories"
            )
        relative = "/".join((*prefix, child.name))
        validate_site_path(relative)
        folded = relative.casefold()
        prior = seen.get(folded)
        if prior is not None:
            raise InvalidManifestError(
                f"site file paths collide case-insensitively: {prior} and {relative}"
            )
        seen[folded] = relative
        if len(entries) >= max_files:
            raise TooManyFilesError(f"site has more than {max_files} files")
        if info.st_size < 0 or info.st_size > max_site_bytes:
            raise SiteTooLargeError(f"site exceeds the {max_site_bytes}-byte limit")
        if totals[0] + info.st_size > max_site_bytes:
            raise SiteTooLargeError(f"site exceeds the {max_site_bytes}-byte limit")
        totals[0] += info.st_size
        entries.append(
            _Entry(relative_path=relative, absolute_path=Path(child.path), size=info.st_size)
        )


def _read_bounded(path: Path, expected_size: int, limit: int) -> bytes:
    """Read at most ``limit`` bytes and require an exact stable file size."""

    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
            trailing = handle.read(1)
    except OSError:
        raise InvalidManifestError("site file is not readable") from None
    if len(data) > limit or trailing:
        raise SiteTooLargeError(f"site exceeds the {limit}-byte limit")
    if len(data) != expected_size:
        raise InvalidManifestError("site file changed while building the manifest")
    return data


def build_site_manifest(
    site_dir: str | os.PathLike[str],
    *,
    max_files: int,
    max_site_bytes: int,
) -> SiteManifest:
    """Validate and read a generated site directory into a stable manifest.

    The caller must have already checked that the feature is enabled if that
    gate is desired; this function performs local file reads only.
    """

    if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
        raise InvalidManifestError("max_files must be a positive integer")
    if (
        not isinstance(max_site_bytes, int)
        or isinstance(max_site_bytes, bool)
        or max_site_bytes < 1
    ):
        raise InvalidManifestError("max_site_bytes must be a positive integer")
    candidate = Path(site_dir)
    try:
        is_junction = getattr(candidate, "is_junction", None)
        if candidate.is_symlink() or bool(callable(is_junction) and is_junction()):
            raise InvalidSiteDirectoryError("site directory must not be a link")
        root = candidate.resolve(strict=True)
    except InvalidSiteDirectoryError:
        raise
    except OSError:
        raise InvalidSiteDirectoryError("site directory does not exist") from None
    if not root.is_dir():
        raise InvalidSiteDirectoryError("site path is not a directory")

    entries: list[_Entry] = []
    seen: dict[str, str] = {}
    _collect_entries(
        root,
        prefix=(),
        is_root=True,
        entries=entries,
        seen=seen,
        totals=[0],
        max_files=max_files,
        max_site_bytes=max_site_bytes,
    )
    entries.sort(key=lambda item: item.relative_path)
    if not entries:
        raise InvalidManifestError("site directory is empty")
    if "index.html" not in {item.relative_path for item in entries}:
        raise InvalidManifestError("site directory must contain index.html at its root")

    files: list[SiteFile] = []
    total_bytes = 0
    for entry in entries:
        remaining = max_site_bytes - total_bytes
        data = _read_bounded(entry.absolute_path, entry.size, remaining)
        total_bytes += len(data)
        digest = hashlib.sha256(data).hexdigest()
        files.append(
            SiteFile(
                path=entry.relative_path,
                size=len(data),
                content_type=content_type_for(entry.relative_path),
                hash=f"sha256:{digest}",
                data=data,
            )
        )
    return SiteManifest(root=root, files=tuple(files), total_bytes=total_bytes)


__all__ = [
    "EXCLUDED_TOP_LEVEL",
    "SiteFile",
    "SiteManifest",
    "build_site_manifest",
    "content_type_for",
    "validate_site_path",
]
