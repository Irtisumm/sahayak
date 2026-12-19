"""Safe object-key and local-relative-path validation.

Remote layout (all under the configured prefix)::

    <prefix>/tasks/<task-slug>/manifest.json
    <prefix>/tasks/<task-slug>/artifacts/<path-digest>-<safe-filename>

Artifact key names never embed raw local paths. A digest of the task-relative
path keeps nested/unusual/Unicode names collision-resistant, while the readable
suffix is reduced to a conservative ASCII alphabet. All keys reject traversal,
ambiguous separators, and control/reserved characters before any transport call.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path, PurePosixPath

from core.cloud.errors import InvalidArtifactPathError, InvalidObjectKeyError

_KEY_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TASK_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WINDOWS_FORBIDDEN = set('<>:"|?*')


def _has_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _validate_key_segment(segment: str) -> None:
    if (
        not segment
        or not _KEY_SEGMENT.fullmatch(segment)
        or ".." in segment
        or segment.endswith(".")
    ):
        raise InvalidObjectKeyError("object key segment failed validation")


def validate_prefix(prefix: str) -> str:
    """Validate the configured object-key prefix (no slash normalization)."""

    if not isinstance(prefix, str) or not prefix:
        raise InvalidObjectKeyError("object key prefix must not be empty")
    if len(prefix.encode("utf-8", errors="strict")) > 512:
        raise InvalidObjectKeyError("object key prefix is too long")
    if prefix.startswith("/") or prefix.endswith("/") or "//" in prefix:
        raise InvalidObjectKeyError("object key prefix must not contain empty segments")
    if "\\" in prefix or _has_control(prefix):
        raise InvalidObjectKeyError("object key prefix contains forbidden characters")
    for segment in prefix.split("/"):
        _validate_key_segment(segment)
    return prefix


def validate_object_key(key: str) -> str:
    """Reject unsafe/ambiguous S3 object keys; keys are never normalized."""

    if not isinstance(key, str) or not key:
        raise InvalidObjectKeyError("object key must not be empty")
    if len(key.encode("utf-8", errors="strict")) > 1024:
        raise InvalidObjectKeyError("object key is too long")
    if key.startswith("/") or key.endswith("/") or "//" in key:
        raise InvalidObjectKeyError("object key must not contain empty segments")
    if "\\" in key or _has_control(key):
        raise InvalidObjectKeyError("object key contains forbidden characters")
    for segment in key.split("/"):
        _validate_key_segment(segment)
    return key


def validate_task_slug(slug: str) -> str:
    """Task slugs appear as one key segment and one local directory name."""

    if not isinstance(slug, str) or not _TASK_SLUG.fullmatch(slug):
        raise InvalidArtifactPathError("task slug failed validation")
    return slug


def validate_relative_path(relative_path: str) -> str:
    """Validate a portable task-relative local path (POSIX separators only)."""

    if not isinstance(relative_path, str) or not relative_path:
        raise InvalidArtifactPathError("artifact relative path must not be empty")
    if len(relative_path.encode("utf-8", errors="strict")) > 1024:
        raise InvalidArtifactPathError("artifact relative path is too long")
    if relative_path.startswith("/") or relative_path.endswith("/") or "//" in relative_path:
        raise InvalidArtifactPathError("artifact relative path must not contain empty segments")
    if "\\" in relative_path or _has_control(relative_path):
        raise InvalidArtifactPathError("artifact relative path contains forbidden characters")
    for part in relative_path.split("/"):
        if part in {".", ".."}:
            raise InvalidArtifactPathError("artifact relative path must not contain traversal")
        if part.endswith(" ") or part.endswith("."):
            raise InvalidArtifactPathError("artifact path component has an ambiguous ending")
        if any(char in _WINDOWS_FORBIDDEN for char in part):
            raise InvalidArtifactPathError("artifact path component contains forbidden characters")
        if len(part.encode("utf-8")) > 255:
            raise InvalidArtifactPathError("artifact path component is too long")
        stem = part.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            raise InvalidArtifactPathError("artifact path component is reserved")
        if not part.strip():
            raise InvalidArtifactPathError("artifact path component must not be blank")
    return relative_path


def _safe_key_filename(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", normalized)
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = cleaned.strip("-._")
    if not cleaned:
        cleaned = "artifact"
    if len(cleaned) > 80:
        base, dot, extension = cleaned.rpartition(".")
        suffix = f".{extension}" if dot and base and 1 <= len(extension) <= 12 else ""
        cleaned = cleaned[: max(1, 80 - len(suffix))].rstrip("-._") + suffix
    cleaned = cleaned.strip("-._")
    return cleaned or "artifact"


def task_prefix(prefix: str, slug: str) -> str:
    validate_prefix(prefix)
    validate_task_slug(slug)
    return f"{prefix}/tasks/{slug}"


def task_manifest_key(prefix: str, slug: str) -> str:
    return validate_object_key(f"{task_prefix(prefix, slug)}/manifest.json")


def artifact_key(prefix: str, slug: str, relative_path: str) -> str:
    """Build the deterministic key for one task-relative artifact path."""

    relative_path = validate_relative_path(relative_path)
    digest = hashlib.sha256(relative_path.encode("utf-8")).hexdigest()[:24]
    filename = _safe_key_filename(PurePosixPath(relative_path).name)
    return validate_object_key(f"{task_prefix(prefix, slug)}/artifacts/{digest}-{filename}")


def local_artifact_path(root: Path, relative_path: str) -> Path:
    """Resolve a validated relative path inside an existing root directory."""

    relative_path = validate_relative_path(relative_path)
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        raise InvalidArtifactPathError("artifact root is unavailable") from None
    if not resolved_root.is_dir():
        raise InvalidArtifactPathError("artifact root is not a directory")
    candidate = (resolved_root / Path(*relative_path.split("/"))).resolve(strict=False)
    if candidate == resolved_root or resolved_root not in candidate.parents:
        raise InvalidArtifactPathError("artifact path escapes its task directory")
    return candidate


__all__ = [
    "artifact_key",
    "local_artifact_path",
    "task_manifest_key",
    "task_prefix",
    "validate_object_key",
    "validate_prefix",
    "validate_relative_path",
    "validate_task_slug",
]
