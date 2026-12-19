"""Task-manifest and artifact persistence/recovery over an artifact store.

This layer reuses the accepted Phase 05 on-disk task contract:

    <results-dir>/<task-slug>/manifest.json
    <results-dir>/<task-slug>/<artifact files>

The local manifest and files are never modified by persistence. A portable,
deterministic remote manifest records each task-relative artifact path, its
object key, size, SHA-256, and content type. Restore validates every checksum
and size, writes into a private staging directory, and only then publishes a
fresh local task directory with absolute paths for the unchanged Telegram
delivery path. Remote manifests never contain host-specific absolute paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from core.cloud.config import HARD_MAX_ARTIFACT_BYTES, R2ArtifactConfig
from core.cloud.errors import (
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    ArtifactTooLargeError,
    CloudArtifactError,
    InvalidArtifactPathError,
    InvalidManifestError,
    LocalArtifactError,
    R2ConfigurationError,
    RestoreTargetExistsError,
)
from core.cloud.keys import (
    artifact_key,
    local_artifact_path,
    task_manifest_key,
    validate_relative_path,
    validate_task_slug,
)
from core.cloud.store import (
    R2ArtifactStore,
    guess_content_type,
    normalize_content_type,
    normalize_sha256,
)

REMOTE_MANIFEST_SCHEMA = "sahayak.r2-artifact-manifest.v1"
MANIFEST_NAME = "manifest.json"
MANIFEST_CONTENT_TYPE = "application/json"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ARTIFACTS_PER_TASK = 256
_READ_CHUNK = 64 * 1024


@dataclass(frozen=True, slots=True)
class ArtifactUploadResult:
    path: str
    object_key: str
    size: int
    sha256: str
    content_type: str
    already_present: bool


@dataclass(frozen=True, slots=True)
class PersistResult:
    task_slug: str
    manifest_key: str
    manifest_sha256: str
    artifacts: tuple[ArtifactUploadResult, ...]
    manifest_already_present: bool

    @property
    def uploaded_artifacts(self) -> int:
        return sum(1 for item in self.artifacts if not item.already_present)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.artifacts)


@dataclass(frozen=True, slots=True)
class RestoreResult:
    task_slug: str
    task_dir: Path
    manifest_path: Path
    manifest_sha256: str
    artifacts: tuple[str, ...]
    total_bytes: int


@dataclass(frozen=True, slots=True)
class VerifyResult:
    task_slug: str
    manifest_key: str
    manifest_sha256: str
    artifacts: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class _LocalArtifact:
    path: str
    source: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _LocalManifest:
    ok: bool
    summary: str
    spend: dict[str, Any]
    artifacts: tuple[_LocalArtifact, ...]


@dataclass(frozen=True, slots=True)
class _RemoteArtifact:
    path: str
    object_key: str
    size: int
    sha256: str
    content_type: str


@dataclass(frozen=True, slots=True)
class _RemoteManifest:
    task_slug: str
    ok: bool
    summary: str
    spend: dict[str, Any]
    artifacts: tuple[_RemoteArtifact, ...]


class _JsonProblem(ValueError):
    """Internal marker for unsafe/non-standard JSON; message never leaves."""


def _reject_constant(value: str) -> Any:
    raise _JsonProblem("non-finite JSON constant")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _JsonProblem("duplicate JSON key")
        result[key] = value
    return result


def _parse_json_object(data: bytes, *, max_bytes: int) -> dict[str, Any]:
    if len(data) > max_bytes:
        raise InvalidManifestError("manifest exceeds the bounded size limit")
    try:
        decoded = data.decode("utf-8")
        parsed = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise InvalidManifestError("manifest is not valid bounded UTF-8 JSON") from None
    if not isinstance(parsed, dict):
        raise InvalidManifestError("manifest top level must be a JSON object")
    return parsed


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_bool(mapping: Mapping[str, Any], key: str, message: str) -> bool:
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise InvalidManifestError(message)
    return value


def _require_str(mapping: Mapping[str, Any], key: str, message: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise InvalidManifestError(message)
    return value


def _require_object(mapping: Mapping[str, Any], key: str, message: str) -> dict[str, Any]:
    value = mapping.get(key)
    if not isinstance(value, dict):
        raise InvalidManifestError(message)
    return value


def _resolve_task_dir(task_dir: str | Path) -> Path:
    try:
        root = Path(task_dir).expanduser().resolve(strict=True)
    except OSError:
        raise LocalArtifactError("task directory is unavailable") from None
    if not root.is_dir():
        raise LocalArtifactError("task path is not a directory")
    return root


def _read_task_manifest(task_dir: Path) -> bytes:
    manifest_path = task_dir / MANIFEST_NAME
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise LocalArtifactError("task manifest is unavailable")
        with manifest_path.open("rb") as handle:
            data = handle.read(MAX_MANIFEST_BYTES + 1)
    except CloudArtifactError:
        raise
    except OSError:
        raise LocalArtifactError("task manifest could not be read") from None
    if len(data) > MAX_MANIFEST_BYTES:
        raise InvalidManifestError("manifest exceeds the bounded size limit")
    return data


def _local_artifact_location(task_root: Path, raw_path: str) -> tuple[Path, str]:
    candidate_path = Path(raw_path)
    if not candidate_path.is_absolute() or ".." in candidate_path.parts:
        raise InvalidManifestError("task manifest contains an unsafe artifact path")
    try:
        resolved = candidate_path.resolve(strict=True)
    except OSError:
        raise LocalArtifactError("task artifact is missing or unreadable") from None
    if not resolved.is_file():
        raise LocalArtifactError("task artifact is not a regular file")
    try:
        relative = resolved.relative_to(task_root).as_posix()
    except ValueError:
        raise InvalidManifestError(
            "task manifest artifact path is outside the task directory"
        ) from None
    try:
        relative = validate_relative_path(relative)
    except CloudArtifactError:
        raise InvalidManifestError("task manifest contains an unsafe artifact path") from None
    return resolved, relative


def _parse_local_manifest(task_root: Path, data: bytes) -> _LocalManifest:
    raw = _parse_json_object(data, max_bytes=MAX_MANIFEST_BYTES)
    ok = _require_bool(raw, "ok", "task manifest does not match the runner contract")
    summary = _require_str(raw, "summary", "task manifest does not match the runner contract")
    spend = _require_object(raw, "spend", "task manifest does not match the runner contract")
    entries = raw.get("artifacts")
    if not isinstance(entries, list):
        raise InvalidManifestError("task manifest does not match the runner contract")
    if len(entries) > MAX_ARTIFACTS_PER_TASK:
        raise InvalidManifestError("task manifest declares too many artifacts")

    artifacts: list[_LocalArtifact] = []
    seen_paths: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidManifestError("task manifest contains an invalid artifact entry")
        raw_path = entry.get("path")
        size = entry.get("size")
        raw_sha = entry.get("sha256")
        if (
            not isinstance(raw_path, str)
            or not _is_int(size)
            or size < 0
            or not isinstance(raw_sha, str)
        ):
            raise InvalidManifestError("task manifest contains an invalid artifact entry")
        try:
            sha = normalize_sha256(raw_sha)
        except ValueError:
            raise InvalidManifestError(
                "task manifest contains an invalid artifact checksum"
            ) from None
        source, relative = _local_artifact_location(task_root, raw_path)
        if relative in seen_paths:
            raise InvalidManifestError("task manifest contains duplicate artifact paths")
        seen_paths.add(relative)
        artifacts.append(_LocalArtifact(path=relative, source=source, size=size, sha256=sha))
    _reject_path_prefix_conflicts(item.path for item in artifacts)
    return _LocalManifest(
        ok=ok,
        summary=summary,
        spend=spend,
        artifacts=tuple(sorted(artifacts, key=lambda item: item.path)),
    )


def _reject_path_prefix_conflicts(paths: Any) -> None:
    ordered = sorted(path.casefold() for path in paths)
    for index, current in enumerate(ordered):
        if index and current == ordered[index - 1]:
            raise InvalidManifestError(
                "task manifest has case-insensitive duplicate artifact paths"
            )
        if index + 1 < len(ordered) and ordered[index + 1].startswith(current + "/"):
            raise InvalidManifestError("task manifest has conflicting artifact paths")


def _target_artifact_path(target_root: Path, relative_path: str) -> Path:
    """Compute a future artifact path under a not-yet-created target root."""

    relative_path = validate_relative_path(relative_path)
    try:
        root = target_root.resolve(strict=False)
    except OSError:
        raise InvalidArtifactPathError("restore target path is invalid") from None
    candidate = (root / Path(*relative_path.split("/"))).resolve(strict=False)
    if candidate == root or root not in candidate.parents:
        raise InvalidArtifactPathError("artifact path escapes its task directory")
    return candidate


def _verify_local_file(artifact: _LocalArtifact, max_bytes: int) -> None:
    try:
        stat = artifact.source.stat()
        if not artifact.source.is_file():
            raise LocalArtifactError("task artifact is not a regular file")
        if stat.st_size > max_bytes:
            raise ArtifactTooLargeError(
                f"artifact exceeds the configured limit of {max_bytes} bytes"
            )
        digest = hashlib.sha256()
        total = 0
        with artifact.source.open("rb") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ArtifactTooLargeError(
                        f"artifact exceeds the configured limit of {max_bytes} bytes"
                    )
                digest.update(chunk)
    except CloudArtifactError:
        raise
    except OSError:
        raise LocalArtifactError("task artifact could not be read") from None
    if total != artifact.size or digest.hexdigest() != artifact.sha256:
        raise ArtifactIntegrityError("local artifact does not match the task manifest checksum")


def _read_local_artifact(artifact: _LocalArtifact, max_bytes: int) -> bytes:
    try:
        if artifact.source.stat().st_size > max_bytes:
            raise ArtifactTooLargeError(
                f"artifact exceeds the configured limit of {max_bytes} bytes"
            )
        with artifact.source.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except CloudArtifactError:
        raise
    except OSError:
        raise LocalArtifactError("task artifact could not be read") from None
    if len(data) > max_bytes:
        raise ArtifactTooLargeError(f"artifact exceeds the configured limit of {max_bytes} bytes")
    if len(data) != artifact.size or hashlib.sha256(data).hexdigest() != artifact.sha256:
        raise ArtifactIntegrityError("local artifact changed while being prepared for upload")
    return data


def _encode_remote_manifest(manifest: _RemoteManifest) -> bytes:
    payload = {
        "schema": REMOTE_MANIFEST_SCHEMA,
        "task_slug": manifest.task_slug,
        "ok": manifest.ok,
        "summary": manifest.summary,
        "spend": manifest.spend,
        "artifacts": [
            {
                "path": item.path,
                "object_key": item.object_key,
                "size": item.size,
                "sha256": item.sha256,
                "content_type": item.content_type,
            }
            for item in manifest.artifacts
        ],
    }
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise InvalidManifestError("task manifest cannot be encoded as remote JSON") from None
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise InvalidManifestError("task manifest is too large to persist remotely")
    return encoded


def _encode_local_manifest(manifest: _RemoteManifest, target_root: Path) -> bytes:
    entries: list[dict[str, Any]] = []
    for item in manifest.artifacts:
        destination = _target_artifact_path(target_root, item.path)
        entries.append(
            {
                "path": str(destination),
                "size": item.size,
                "sha256": item.sha256,
            }
        )
    payload = {
        "ok": manifest.ok,
        "summary": manifest.summary,
        "artifacts": entries,
        "spend": manifest.spend,
    }
    try:
        encoded = (
            json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
            ).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError):
        raise InvalidManifestError("recovered task manifest cannot be encoded") from None
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise InvalidManifestError("recovered task manifest exceeds the bounded size limit")
    return encoded


def _parse_remote_manifest(data: bytes, *, slug: str, config: R2ArtifactConfig) -> _RemoteManifest:
    raw = _parse_json_object(data, max_bytes=MAX_MANIFEST_BYTES)
    if raw.get("schema") != REMOTE_MANIFEST_SCHEMA:
        raise InvalidManifestError("remote manifest schema is not supported")
    manifest_slug = raw.get("task_slug")
    if not isinstance(manifest_slug, str) or manifest_slug != slug:
        raise InvalidManifestError("remote manifest task slug does not match the requested task")
    ok = _require_bool(raw, "ok", "remote manifest does not match the artifact contract")
    summary = _require_str(raw, "summary", "remote manifest does not match the artifact contract")
    spend = _require_object(raw, "spend", "remote manifest does not match the artifact contract")
    entries = raw.get("artifacts")
    if not isinstance(entries, list):
        raise InvalidManifestError("remote manifest does not match the artifact contract")
    if len(entries) > MAX_ARTIFACTS_PER_TASK:
        raise InvalidManifestError("remote manifest declares too many artifacts")

    artifacts: list[_RemoteArtifact] = []
    seen_paths: set[str] = set()
    seen_keys: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidManifestError("remote manifest contains an invalid artifact entry")
        raw_path = entry.get("path")
        raw_key = entry.get("object_key")
        size = entry.get("size")
        raw_sha = entry.get("sha256")
        raw_content_type = entry.get("content_type")
        if (
            not isinstance(raw_path, str)
            or not isinstance(raw_key, str)
            or not _is_int(size)
            or size < 0
            or not isinstance(raw_sha, str)
            or not isinstance(raw_content_type, str)
        ):
            raise InvalidManifestError("remote manifest contains an invalid artifact entry")
        if size > HARD_MAX_ARTIFACT_BYTES:
            raise ArtifactTooLargeError(
                f"remote artifact exceeds the hard limit of {HARD_MAX_ARTIFACT_BYTES} bytes"
            )
        try:
            relative = validate_relative_path(raw_path)
        except CloudArtifactError:
            raise InvalidManifestError("remote manifest contains an unsafe artifact path") from None
        try:
            expected_key = artifact_key(config.prefix, slug, relative)
        except CloudArtifactError:
            raise InvalidManifestError("remote manifest contains an unsafe artifact key") from None
        if raw_key != expected_key:
            raise InvalidManifestError(
                "remote manifest artifact key is outside the expected task layout"
            )
        try:
            sha = normalize_sha256(raw_sha)
        except ValueError:
            raise InvalidManifestError(
                "remote manifest contains an invalid artifact checksum"
            ) from None
        try:
            content_type = normalize_content_type(raw_content_type)
        except ValueError:
            raise InvalidManifestError("remote manifest contains an invalid content type") from None
        if relative in seen_paths or raw_key in seen_keys:
            raise InvalidManifestError("remote manifest contains duplicate artifacts")
        seen_paths.add(relative)
        seen_keys.add(raw_key)
        artifacts.append(
            _RemoteArtifact(
                path=relative,
                object_key=raw_key,
                size=size,
                sha256=sha,
                content_type=content_type,
            )
        )
    _reject_path_prefix_conflicts(item.path for item in artifacts)
    return _RemoteManifest(
        task_slug=slug,
        ok=ok,
        summary=summary,
        spend=spend,
        artifacts=tuple(sorted(artifacts, key=lambda item: item.path)),
    )


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _resolve_restore_root(results_dir: str | Path) -> Path:
    try:
        return Path(results_dir).expanduser().resolve(strict=False)
    except OSError:
        raise LocalArtifactError("restore results directory is invalid") from None


def _prepare_restore_root(root: Path) -> None:
    if _path_present(root) and not root.is_dir():
        raise LocalArtifactError("restore results path is not a directory")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise LocalArtifactError("restore results directory could not be created") from None
    if not root.is_dir():
        raise LocalArtifactError("restore results path is not a directory")


def _make_staging_dir(root: Path, slug: str) -> Path:
    try:
        return Path(tempfile.mkdtemp(prefix=f".{slug}.restore-", dir=str(root)))
    except OSError:
        raise LocalArtifactError("restore staging directory could not be created") from None


def _write_staged_artifact(root: Path, relative_path: str, data: bytes) -> None:
    destination = local_artifact_path(root, relative_path)
    _write_new_file_atomic(destination, data)


def _write_new_file_atomic(destination: Path, data: bytes) -> None:
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise LocalArtifactError("recovered artifact destination already exists")
        descriptor, temporary_name = tempfile.mkstemp(prefix=".part-", dir=str(destination.parent))
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except CloudArtifactError:
        raise
    except OSError:
        raise LocalArtifactError("recovered artifact could not be written") from None


class TaskArtifactArchive:
    """Persist, verify, and recover accepted task manifests and artifacts."""

    def __init__(self, store: R2ArtifactStore) -> None:
        self.store = store

    @property
    def _prefix(self) -> str:
        return self.store.config.prefix

    def _require_enabled(self) -> None:
        if not self.store.enabled:
            raise R2ConfigurationError("R2 artifact storage is disabled")

    async def persist_task(self, task_dir: str | Path) -> PersistResult:
        """Upload all manifest artifacts plus the portable manifest.

        Local files/manifest are only read. Artifacts upload first and the
        manifest last, so a partially completed upload never looks recoverable.
        Repeating the call is idempotent when content is unchanged.
        """

        self._require_enabled()
        task_root = await asyncio.to_thread(_resolve_task_dir, task_dir)
        slug = validate_task_slug(task_root.name)
        manifest_bytes = await asyncio.to_thread(_read_task_manifest, task_root)
        local_manifest = await asyncio.to_thread(_parse_local_manifest, task_root, manifest_bytes)
        for artifact in local_manifest.artifacts:
            await asyncio.to_thread(
                _verify_local_file, artifact, self.store.config.max_artifact_bytes
            )

        uploads: list[ArtifactUploadResult] = []
        remote_artifacts: list[_RemoteArtifact] = []
        for artifact in local_manifest.artifacts:
            data = await asyncio.to_thread(
                _read_local_artifact, artifact, self.store.config.max_artifact_bytes
            )
            content_type = guess_content_type(Path(artifact.path).name)
            key = artifact_key(self._prefix, slug, artifact.path)
            put = await self.store.put_object(
                key,
                data,
                content_type=content_type,
                sha256=artifact.sha256,
            )
            uploads.append(
                ArtifactUploadResult(
                    path=artifact.path,
                    object_key=key,
                    size=put.size,
                    sha256=put.sha256,
                    content_type=put.content_type,
                    already_present=put.already_present,
                )
            )
            remote_artifacts.append(
                _RemoteArtifact(
                    path=artifact.path,
                    object_key=key,
                    size=put.size,
                    sha256=put.sha256,
                    content_type=put.content_type,
                )
            )

        remote_manifest = _RemoteManifest(
            task_slug=slug,
            ok=local_manifest.ok,
            summary=local_manifest.summary,
            spend=local_manifest.spend,
            artifacts=tuple(remote_artifacts),
        )
        manifest_bytes = await asyncio.to_thread(_encode_remote_manifest, remote_manifest)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_key = task_manifest_key(self._prefix, slug)
        put_manifest = await self.store.put_object(
            manifest_key,
            manifest_bytes,
            content_type=MANIFEST_CONTENT_TYPE,
            sha256=manifest_sha,
        )
        return PersistResult(
            task_slug=slug,
            manifest_key=manifest_key,
            manifest_sha256=manifest_sha,
            artifacts=tuple(uploads),
            manifest_already_present=put_manifest.already_present,
        )

    async def verify_task(self, task_slug: str) -> VerifyResult:
        """Download and verify the remote manifest and every artifact."""

        self._require_enabled()
        slug = validate_task_slug(task_slug)
        manifest, manifest_key, manifest_sha = await self._fetch_remote_manifest(slug)
        total = 0
        for artifact in manifest.artifacts:
            result = await self.store.get_object(
                artifact.object_key,
                expected_sha256=artifact.sha256,
                expected_size=artifact.size,
                expected_content_type=artifact.content_type,
            )
            total += result.size
        return VerifyResult(
            task_slug=slug,
            manifest_key=manifest_key,
            manifest_sha256=manifest_sha,
            artifacts=len(manifest.artifacts),
            total_bytes=total,
        )

    async def restore_task(self, task_slug: str, results_dir: str | Path) -> RestoreResult:
        """Recover a task into ``<results_dir>/<slug>`` with verification.

        Existing targets are never overwritten. Every artifact and the new local
        manifest are written in a private sibling staging directory; the target
        only appears after all integrity checks and writes succeed.
        """

        self._require_enabled()
        slug = validate_task_slug(task_slug)
        manifest, _manifest_key, manifest_sha = await self._fetch_remote_manifest(slug)

        root = await asyncio.to_thread(_resolve_restore_root, results_dir)
        target_root = root / slug
        if await asyncio.to_thread(_path_present, target_root):
            raise RestoreTargetExistsError("restore target already exists")
        await asyncio.to_thread(_prepare_restore_root, root)
        if await asyncio.to_thread(_path_present, target_root):
            raise RestoreTargetExistsError("restore target already exists")

        staging = await asyncio.to_thread(_make_staging_dir, root, slug)
        finalized = False
        try:
            total = 0
            for artifact in manifest.artifacts:
                result = await self.store.get_object(
                    artifact.object_key,
                    expected_sha256=artifact.sha256,
                    expected_size=artifact.size,
                    expected_content_type=artifact.content_type,
                )
                await asyncio.to_thread(_write_staged_artifact, staging, artifact.path, result.data)
                total += result.size

            local_manifest_bytes = await asyncio.to_thread(
                _encode_local_manifest, manifest, target_root
            )
            await asyncio.to_thread(
                _write_new_file_atomic,
                staging / MANIFEST_NAME,
                local_manifest_bytes,
            )

            if await asyncio.to_thread(_path_present, target_root):
                raise RestoreTargetExistsError("restore target already exists")
            try:
                await asyncio.to_thread(staging.rename, target_root)
            except OSError:
                if await asyncio.to_thread(_path_present, target_root):
                    raise RestoreTargetExistsError("restore target already exists") from None
                raise LocalArtifactError(
                    "recovered task directory could not be finalized"
                ) from None
            finalized = True
        finally:
            if not finalized:
                shutil.rmtree(staging, ignore_errors=True)

        return RestoreResult(
            task_slug=slug,
            task_dir=target_root,
            manifest_path=target_root / MANIFEST_NAME,
            manifest_sha256=manifest_sha,
            artifacts=tuple(item.path for item in manifest.artifacts),
            total_bytes=total,
        )

    async def _fetch_remote_manifest(self, slug: str) -> tuple[_RemoteManifest, str, str]:
        manifest_key = task_manifest_key(self._prefix, slug)
        info = await self.store.head_object(manifest_key)
        if info is None:
            raise ArtifactNotFoundError("remote task manifest was not found")
        if info.size > MAX_MANIFEST_BYTES:
            raise InvalidManifestError("remote task manifest exceeds the bounded size limit")
        if info.sha256 is None:
            raise ArtifactIntegrityError("remote task manifest is missing integrity metadata")
        try:
            manifest_sha = normalize_sha256(info.sha256)
        except ValueError:
            raise ArtifactIntegrityError(
                "remote task manifest checksum metadata is invalid"
            ) from None
        result = await self.store.get_object(
            manifest_key,
            expected_sha256=manifest_sha,
            expected_size=info.size,
            expected_content_type=MANIFEST_CONTENT_TYPE,
        )
        manifest = _parse_remote_manifest(result.data, slug=slug, config=self.store.config)
        return manifest, manifest_key, manifest_sha


__all__ = [
    "MANIFEST_CONTENT_TYPE",
    "MANIFEST_NAME",
    "MAX_ARTIFACTS_PER_TASK",
    "MAX_MANIFEST_BYTES",
    "REMOTE_MANIFEST_SCHEMA",
    "ArtifactUploadResult",
    "PersistResult",
    "RestoreResult",
    "TaskArtifactArchive",
    "VerifyResult",
]
