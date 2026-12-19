"""Checksum-verified recovery for missing agent-task documents.

The outbox keeps its original absolute document path. When optional R2 storage
is enabled and that file is missing, restore the complete remote task into a
private sibling directory, then hard-link only the requested artifact into its
old location. Existing files are never overwritten and a restored checksum must
match before Telegram can send it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from apps.cloud_artifacts import config_from_settings, restore_task_artifacts
from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import (
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    InvalidArtifactPathError,
    LocalArtifactError,
)
from core.cloud.keys import validate_relative_path, validate_task_slug
from core.cloud.store import R2ArtifactStore
from core.cloud.transport import ObjectTransport

_REPO = Path(__file__).resolve().parents[1]
_TASK_DEDUPE = re.compile(r"^agent-task:([A-Za-z0-9][A-Za-z0-9_-]{0,63}):artifact:\d+$")


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _results_root(settings: object) -> Path:
    configured = os.environ.get("SAHAYAK_TASK_RESULTS_DIR")
    if configured is None:
        configured = str(getattr(settings, "sahayak_task_results_dir", "data/agent-tasks"))
    candidate = Path(configured.strip() or "data/agent-tasks").expanduser()
    if not candidate.is_absolute():
        candidate = _REPO / candidate
    try:
        return candidate.resolve(strict=False)
    except OSError:
        raise InvalidArtifactPathError("task results path is invalid") from None


def _task_location(document_path: Path, results_root: Path) -> tuple[str, str, Path] | None:
    if not document_path.is_absolute():
        raise InvalidArtifactPathError("document path must be absolute")
    try:
        resolved = document_path.resolve(strict=False)
        relative_to_results = resolved.relative_to(results_root)
    except (OSError, ValueError):
        return None
    parts = relative_to_results.parts
    if len(parts) < 2:
        return None
    slug = validate_task_slug(parts[0])
    relative = validate_relative_path(Path(*parts[1:]).as_posix())
    return slug, relative, resolved


def _restored_metadata(manifest_path: Path, source: Path) -> tuple[int, str]:
    try:
        with manifest_path.open("rb") as handle:
            data = handle.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        manifest = json.loads(data)
        entries = manifest["artifacts"]
        if not isinstance(entries, list):
            raise ValueError
        resolved_source = source.resolve(strict=True)
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and Path(entry["path"]).resolve(strict=False) == resolved_source
        ]
        if len(matches) != 1:
            raise ValueError
        entry: dict[str, Any] = matches[0]
        size = entry["size"]
        sha256 = entry["sha256"]
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or not isinstance(sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha256)
        ):
            raise ValueError
        return size, sha256
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise ArtifactIntegrityError(
            "restored manifest does not identify the requested artifact"
        ) from None


def _verify_file(path: Path, expected_size: int, expected_sha256: str) -> None:
    try:
        if path.is_symlink() or not path.is_file():
            raise ArtifactIntegrityError("artifact is not a regular local file")
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > expected_size:
                    raise ArtifactIntegrityError("artifact exceeds its restored manifest size")
                digest.update(chunk)
    except ArtifactIntegrityError:
        raise
    except OSError:
        raise LocalArtifactError("restored artifact could not be read") from None
    if total != expected_size or digest.hexdigest() != expected_sha256:
        raise ArtifactIntegrityError("artifact does not match its restored manifest checksum")


def _publish_missing(
    source: Path, destination: Path, task_root: Path, size: int, sha256: str
) -> None:
    """Atomically link a verified file without replacing a concurrent writer."""

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        resolved_root = task_root.resolve(strict=True)
        resolved_parent = destination.parent.resolve(strict=True)
        if not resolved_root.is_dir() or (
            resolved_parent != resolved_root and resolved_root not in resolved_parent.parents
        ):
            raise InvalidArtifactPathError("artifact destination escapes its task directory")
    except InvalidArtifactPathError:
        raise
    except OSError:
        raise LocalArtifactError("artifact destination could not be prepared") from None

    try:
        os.link(source, destination)
        return
    except FileExistsError:
        # Another process may have recovered the same outbox item. Accept only
        # byte-identical content; never replace or hide a conflicting file.
        _verify_file(destination, size, sha256)
        return
    except OSError:
        raise LocalArtifactError(
            "restored artifact could not be published without overwrite"
        ) from None


async def recover_missing_document(
    document_path: str | Path,
    *,
    settings: object,
    dedupe_key: str | None,
    config: R2ArtifactConfig | None = None,
    transport: ObjectTransport | None = None,
    store: R2ArtifactStore | None = None,
) -> bool:
    """Return True when the original path is available for Telegram delivery.

    Disabled storage returns False for a missing path without importing an SDK,
    creating directories, or calling a transport. Non-agent documents retain
    the existing local-only behavior even when R2 is enabled.
    """

    original = await asyncio.to_thread(Path(document_path).expanduser)
    if await asyncio.to_thread(_path_present, original):
        return True
    selected = (
        config
        if config is not None
        else store.config
        if store is not None
        else config_from_settings(settings)
    )
    if not selected.enabled:
        return False

    results_root = _results_root(settings)
    location = _task_location(original, results_root)
    if location is None:
        return False
    slug, relative, destination = location
    match = _TASK_DEDUPE.fullmatch(dedupe_key or "")
    if match is None or match.group(1) != slug:
        return False

    try:
        results_root.mkdir(parents=True, exist_ok=True)
        if not results_root.is_dir():
            raise OSError
    except OSError:
        raise LocalArtifactError("task results directory could not be prepared") from None

    # The staging root is on the same filesystem as the destination, allowing
    # an atomic no-overwrite hard link after the archive verifies every file.
    with tempfile.TemporaryDirectory(prefix=".r2-outbox-", dir=results_root) as staging:
        restored = await restore_task_artifacts(
            slug,
            staging,
            config=selected,
            transport=transport,
            store=store,
        )
        if relative not in restored.artifacts:
            raise ArtifactNotFoundError("remote task does not contain the requested artifact")
        source = restored.task_dir / Path(*relative.split("/"))
        size, sha256 = await asyncio.to_thread(_restored_metadata, restored.manifest_path, source)
        await asyncio.to_thread(_verify_file, source, size, sha256)
        task_root = results_root / slug
        await asyncio.to_thread(_publish_missing, source, destination, task_root, size, sha256)
    return True


__all__ = ["recover_missing_document"]
