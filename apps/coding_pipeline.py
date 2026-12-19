"""Generic coding pipeline built on the persistent project workspace.

The module composes four small pieces around ``apps.project_workspace``:

* :func:`build_project_prompt` — create a follow-up worker prompt that edits
  existing project files in place and returns an artifact manifest.
* :func:`commit_manifest_artifacts` — validate manifest artifacts and copy
  only safe, non-empty, non-credential files into a new immutable project
  version through the existing ``commit_version`` flow.
* :func:`validate_static_site` — lint a static site snapshot (``index.html``,
  local CSS/JS references, absolute local paths and non-empty assets).
* :func:`build_preview_plan` — describe a local static preview and zip plan
  for the current committed version.  It never starts a server, writes a zip,
  deploys publicly or uses the network.

All filesystem safety rules (owner/project validation, symlink rejection,
credential-shaped names, immutable versions, atomic commits) come from
``apps.project_workspace``; this module does not duplicate them.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from apps import project_workspace as workspace
from apps.project_workspace import (
    ProjectWorkspaceError,
    build_followup_prompt,
    commit_version,
    load_project,
)

PIPELINE_SCHEMA = "sahayak.phase07.coding_pipeline.v1"
STATIC_SITE_SCHEMA = "sahayak.phase07.static_site.v1"
PREVIEW_PLAN_SCHEMA = "sahayak.phase07.preview_plan.v1"

MAX_PROMPT_FILES = 200
MAX_PROMPT_FILE_CHARS = 4000

_TEXT_SUFFIXES = frozenset(
    {
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".json",
        ".svg",
        ".txt",
        ".xml",
        ".md",
        ".map",
        ".webmanifest",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FILE_URL_RE = re.compile(r"\bfile:/+", re.IGNORECASE)
_URL_STRIP_RE = re.compile(r"(?:https?:)?//[^\s\"'<>)]+", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z]:[\\/]")
_UNC_PATH_RE = re.compile(r"(?<![\\])\\\\[A-Za-z0-9.$_-]+\\[A-Za-z0-9.$_-]+")
_POSIX_LOCAL_RE = re.compile(
    r"(?<![\w./:-])/"
    r"(?:Users|home|root|tmp|var|opt|mnt|media|private|etc|usr|workspace|"
    r"Volumes|Applications|Library|System|data|app|srv|run|proc|dev|bin|sbin|lib|boot)"
    r"(?=/|\b)"
)
_HOME_DIR_RE = re.compile(r"(?:^|[\s\"'=(,;])~[\\/]")

_TAG_RE = re.compile(r"<(link|script)\b([^>]*)>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_EXTERNAL_SCHEMES = frozenset({"http", "https"})
_IGNORED_SCHEMES = frozenset({"data", "blob", "mailto", "tel", "javascript", "about"})


class CodingPipelineError(ValueError):
    """Base error for coding pipeline validation and commit failures."""


class ManifestError(CodingPipelineError):
    """The worker manifest is malformed, incomplete or fails integrity checks."""


class UnsafeArtifactError(CodingPipelineError):
    """An artifact is empty, credential-like, a link or escapes the project."""


class StaticSiteValidationError(CodingPipelineError):
    """A static site snapshot failed validation."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        self.report: dict[str, Any] = {
            "schema": STATIC_SITE_SCHEMA,
            "ok": False,
            "errors": list(self.errors),
        }
        super().__init__("static site validation failed: " + "; ".join(self.errors))


@dataclass(frozen=True)
class _RawArtifact:
    source: Path | None
    content: bytes | None
    explicit_relative: Any
    declared_size: Any
    declared_sha256: Any


@dataclass(frozen=True)
class _ArtifactSpec:
    relative_path: str
    source: Path | None
    content: bytes | None
    size: int
    sha256: str


def _error_with_cause(message: str, cause: BaseException | None = None) -> CodingPipelineError:
    error = CodingPipelineError(message)
    if cause is not None:
        error.__cause__ = cause
    return error


def _get_field(item: Any, *names: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            return getattr(item, name)
    return default


def _resolve_project(
    project: Mapping[str, Any] | str | os.PathLike[str],
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Load validated project metadata from workspace metadata or a directory."""

    owner_key: Any = None
    project_id: Any = None
    path_value: Any = None
    if isinstance(project, Mapping):
        owner_key = project.get("owner_key")
        project_id = project.get("project_id")
        path_value = project.get("path") or project.get("project_dir")
        if root is None:
            root = project.get("root")
    else:
        try:
            path_value = os.fspath(project)
        except TypeError as exc:
            raise _error_with_cause(
                "project must be workspace metadata or a project directory", exc
            ) from exc

    if path_value is not None:
        try:
            path_obj = Path(path_value)
        except TypeError as exc:
            raise _error_with_cause("project path is invalid", exc) from exc
        if not owner_key:
            owner_key = path_obj.parent.name
        if not project_id:
            project_id = path_obj.name
        if root is None and path_obj.is_absolute():
            root = str(path_obj.parent.parent)

    if not isinstance(owner_key, str) or not owner_key:
        raise CodingPipelineError("project metadata is missing owner_key")
    if not isinstance(project_id, str) or not project_id:
        raise CodingPipelineError("project metadata is missing project_id")
    try:
        return load_project(owner_key, project_id, root=root)
    except ProjectWorkspaceError:
        raise


def _normalize_relative_path(raw: Any, *, label: str = "relative path") -> str:
    """Validate a POSIX project-relative path using workspace safety rules."""

    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str):
        raise UnsafeArtifactError(f"{label} must be a string")
    if not raw or raw != raw.strip():
        raise UnsafeArtifactError(f"{label} must not be empty or padded: {raw!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise UnsafeArtifactError(f"{label} contains control characters")
    if "\\" in raw:
        raise UnsafeArtifactError(f"{label} must use forward slashes: {raw!r}")
    if raw.startswith(("/", "~")) or ":" in raw:
        raise UnsafeArtifactError(f"{label} must be project-relative: {raw!r}")
    parts = raw.split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            raise UnsafeArtifactError(f"{label} escapes the project: {raw!r}")
        if part != part.rstrip(" ."):
            raise UnsafeArtifactError(f"{label} has an unsafe Windows suffix: {raw!r}")
        if workspace._is_credential_name(part):
            raise UnsafeArtifactError(f"credential-like name rejected: {raw!r}")
        if workspace._is_windows_reserved(part):
            raise UnsafeArtifactError(f"reserved name rejected: {raw!r}")
    normalized = "/".join(parts)
    try:
        base = Path(tempfile.gettempdir()).resolve()
        workspace._ensure_under(base, base / Path(*parts), label=label)
    except (ProjectWorkspaceError, OSError) as exc:
        raise UnsafeArtifactError(str(exc)) from exc
    return normalized


def _content_bytes(value: Any) -> bytes:
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    raise ManifestError("artifact content must be text or bytes")


def _collect_raw_artifacts(artifacts: Any) -> list[_RawArtifact]:
    if artifacts is None:
        raise ManifestError("manifest artifacts are required")

    items: Any
    if isinstance(artifacts, Mapping):
        if "artifacts" in artifacts:
            items = artifacts["artifacts"]
        elif artifacts and all(
            isinstance(value, (str, bytes, bytearray)) for value in artifacts.values()
        ):
            # Convenience form: {relative_path: content}.
            return [
                _RawArtifact(None, _content_bytes(content), relative, None, None)
                for relative, content in artifacts.items()
            ]
        else:
            raise ManifestError("manifest must include an artifacts list")
    elif (
        not isinstance(artifacts, (str, bytes, bytearray, os.PathLike))
        and hasattr(artifacts, "artifacts")
    ):
        items = artifacts.artifacts
    else:
        items = artifacts

    if isinstance(items, (str, bytes, bytearray, os.PathLike)) or items is None:
        raise ManifestError("manifest artifacts must be a list")
    if not isinstance(items, Sequence):
        try:
            items = list(items)
        except TypeError as exc:
            raise ManifestError("manifest artifacts must be a list") from exc
    else:
        items = list(items)
    if not items:
        raise ManifestError("manifest contains no artifacts")

    raw: list[_RawArtifact] = []
    for item in items:
        if isinstance(item, (str, os.PathLike)):
            raw.append(_RawArtifact(Path(item), None, None, None, None))
            continue
        if not isinstance(item, Mapping) and not any(
            hasattr(item, name) for name in ("path", "source", "relative_path")
        ):
            raise ManifestError("manifest artifact entry is not a file entry")
        raw_path = _get_field(item, "path", "source", "file")
        raw_content = _get_field(item, "content", "data")
        explicit_relative = _get_field(item, "relative_path", "relative", "project_path")
        declared_size = _get_field(item, "size")
        declared_sha = _get_field(item, "sha256")
        if raw_path is not None and raw_content is not None:
            raise ManifestError("manifest artifact cannot have both path and content")
        if raw_content is not None:
            if explicit_relative is None:
                raise ManifestError("inline artifact content requires relative_path")
            raw.append(
                _RawArtifact(
                    None,
                    _content_bytes(raw_content),
                    explicit_relative,
                    declared_size,
                    declared_sha,
                )
            )
        elif raw_path is not None:
            if not isinstance(raw_path, (str, os.PathLike)):
                raise ManifestError("artifact path must be a string or path")
            raw.append(
                _RawArtifact(
                    Path(raw_path),
                    None,
                    explicit_relative,
                    declared_size,
                    declared_sha,
                )
            )
        else:
            raise ManifestError("manifest artifact is missing path or content")
    return raw


def _check_declared_size(declared: Any, actual: int) -> None:
    if declared is None:
        return
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0:
        raise ManifestError("artifact size in manifest is invalid")
    if declared != actual:
        raise ManifestError("artifact size does not match the manifest")


def _check_declared_sha256(declared: Any, actual: str) -> None:
    if declared is None:
        return
    if not isinstance(declared, str):
        raise ManifestError("artifact sha256 in manifest is invalid")
    expected = declared.strip().lower()
    if expected.startswith("sha256:"):
        expected = expected[7:]
    if not _SHA256_RE.fullmatch(expected):
        raise ManifestError("artifact sha256 in manifest is invalid")
    if expected != actual:
        raise ManifestError("artifact sha256 does not match the manifest")


def _common_source_base(sources: list[Path], project_path: Path | None) -> Path:
    if project_path is not None:
        staging_parent = project_path / ".staging"
        staging_roots: set[Path] = set()
        for source in sources:
            try:
                relative = source.relative_to(staging_parent)
            except ValueError:
                continue
            if len(relative.parts) >= 2:
                staging_roots.add(staging_parent / relative.parts[0])
        if len(staging_roots) == 1:
            stage = next(iter(staging_roots))
            if all(source.is_relative_to(stage) for source in sources):
                return stage

    if len(sources) == 1:
        return sources[0].parent
    try:
        common = os.path.commonpath([str(source) for source in sources])
    except ValueError as exc:
        raise ManifestError("artifacts do not share a common project directory") from exc
    if not common:
        raise ManifestError("artifacts do not share a common project directory")
    base = Path(common)
    if base in sources:
        base = base.parent
    return base


def _build_specs(
    raw_items: list[_RawArtifact],
    *,
    meta: Mapping[str, Any],
    source_root: str | os.PathLike[str] | None,
) -> list[_ArtifactSpec]:
    normalized_raw: list[_RawArtifact] = []
    for raw in raw_items:
        if raw.source is not None:
            if not raw.source.is_absolute():
                raise UnsafeArtifactError("artifact source path must be absolute")
            source = Path(os.path.normpath(str(raw.source)))
            normalized_raw.append(
                _RawArtifact(
                    source,
                    raw.content,
                    raw.explicit_relative,
                    raw.declared_size,
                    raw.declared_sha256,
                )
            )
        else:
            normalized_raw.append(raw)

    inferred_sources = [
        raw.source
        for raw in normalized_raw
        if raw.source is not None and raw.explicit_relative is None
    ]
    base: Path | None = None
    if source_root is not None:
        try:
            root_candidate = Path(source_root)
            if not root_candidate.is_absolute():
                root_candidate = (Path.cwd() / root_candidate).resolve(strict=False)
            else:
                root_candidate = root_candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ManifestError("source_root is invalid") from exc
        if workspace._is_link(root_candidate) or not root_candidate.is_dir():
            raise ManifestError("source_root must be a regular directory")
        base = root_candidate
    elif inferred_sources:
        project_path = Path(meta["path"]) if meta.get("path") else None
        base = _common_source_base(inferred_sources, project_path)

    specs: list[_ArtifactSpec] = []
    seen: dict[str, str] = {}
    for raw in normalized_raw:
        if raw.explicit_relative is not None:
            relative_raw = raw.explicit_relative
            if isinstance(relative_raw, os.PathLike):
                relative_raw = os.fspath(relative_raw)
            relative = _normalize_relative_path(relative_raw)
        else:
            if raw.source is None or base is None:
                raise ManifestError("artifact is missing relative_path")
            try:
                relative = raw.source.relative_to(base).as_posix()
            except ValueError as exc:
                raise ManifestError(
                    "artifact source path is outside the project source root"
                ) from exc
            relative = _normalize_relative_path(relative)
        folded = relative.casefold()
        if folded in seen:
            raise ManifestError(f"duplicate artifact path: {relative}")

        if raw.source is not None:
            source = raw.source
            if workspace._is_link(source):
                raise UnsafeArtifactError(f"artifact must not be a symlink: {relative}")
            if workspace._is_credential_name(source.name):
                raise UnsafeArtifactError(
                    f"credential-like source file rejected: {source.name}"
                )
            try:
                resolved = source.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ManifestError(f"artifact file is unavailable: {relative}") from exc
            if workspace._is_link(resolved):
                raise UnsafeArtifactError(f"artifact must not be a symlink: {relative}")
            if not resolved.is_file():
                raise ManifestError(f"artifact is not a regular file: {relative}")
            size = resolved.stat().st_size
            if size == 0:
                raise UnsafeArtifactError(f"empty artifact rejected: {relative}")
            sha256 = workspace._sha256_file(resolved)
            _check_declared_size(raw.declared_size, size)
            _check_declared_sha256(raw.declared_sha256, sha256)
            spec = _ArtifactSpec(relative, resolved, None, size, sha256)
        else:
            assert raw.content is not None
            data = raw.content
            if not data:
                raise UnsafeArtifactError(f"empty artifact rejected: {relative}")
            size = len(data)
            sha256 = hashlib.sha256(data).hexdigest()
            _check_declared_size(raw.declared_size, size)
            _check_declared_sha256(raw.declared_sha256, sha256)
            spec = _ArtifactSpec(relative, None, data, size, sha256)

        seen[folded] = relative
        specs.append(spec)

    ordered = sorted(specs, key=lambda item: item.relative_path)
    for index, current in enumerate(ordered):
        for other in ordered[index + 1 :]:
            if other.relative_path.startswith(current.relative_path + "/") or (
                current.relative_path.startswith(other.relative_path + "/")
            ):
                raise ManifestError(
                    "artifact paths conflict as both file and directory: "
                    f"{current.relative_path} and {other.relative_path}"
                )
    return ordered


def commit_manifest_artifacts(
    project: Mapping[str, Any] | str | os.PathLike[str],
    artifacts: Any,
    *,
    message: str | None = None,
    root: str | os.PathLike[str] | None = None,
    source_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Copy validated manifest artifacts into a new immutable project version.

    Each artifact must identify an absolute, regular, non-link source file (or
    inline content) and a safe project-relative destination.  Credential-like
    names, empty files, path traversal, symlinks and size/hash mismatches are
    rejected before any version is created.  The new version is committed
    through :func:`apps.project_workspace.commit_version`.
    """

    meta = _resolve_project(project, root=root)
    raw_items = _collect_raw_artifacts(artifacts)
    specs = _build_specs(raw_items, meta=meta, source_root=source_root)
    if not specs:
        raise ManifestError("manifest contains no committable artifacts")

    with tempfile.TemporaryDirectory(prefix="sahayak-coding-stage-") as temporary:
        staging = Path(temporary).resolve()
        for spec in specs:
            destination = staging / Path(*spec.relative_path.split("/"))
            try:
                resolved_destination = workspace._ensure_under(
                    staging, destination, label="artifact destination"
                )
            except ProjectWorkspaceError as exc:
                raise UnsafeArtifactError(str(exc)) from exc
            resolved_destination.parent.mkdir(parents=True, exist_ok=True)
            if spec.content is not None:
                resolved_destination.write_bytes(spec.content)
            else:
                assert spec.source is not None
                try:
                    shutil.copyfile(spec.source, resolved_destination)
                except OSError as exc:
                    raise ManifestError(
                        f"could not copy artifact: {spec.relative_path}"
                    ) from exc
            if resolved_destination.stat().st_size != spec.size:
                raise ManifestError(
                    f"artifact changed while committing: {spec.relative_path}"
                )
            if workspace._sha256_file(resolved_destination) != spec.sha256:
                raise ManifestError(
                    f"artifact changed while committing: {spec.relative_path}"
                )
        effective_root = (
            root if root is not None else str(Path(meta["path"]).parent.parent)
        )
        result = commit_version(
            meta["owner_key"],
            meta["project_id"],
            staging,
            root=effective_root,
            message=message,
        )

    version_path = Path(result["path"])
    result = dict(result)
    result["pipeline_schema"] = PIPELINE_SCHEMA
    result["artifacts"] = [
        {
            "relative_path": spec.relative_path,
            "path": str(version_path / Path(*spec.relative_path.split("/"))),
            "size": spec.size,
            "sha256": spec.sha256,
            "verified": True,
        }
        for spec in specs
    ]
    return result


def _iter_regular_files(root: Path) -> list[tuple[str, Path]]:
    if workspace._is_link(root) or not root.is_dir():
        raise CodingPipelineError("project version directory is invalid")
    entries: list[tuple[str, Path]] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            if workspace._is_link(current_path / dirname):
                dirnames.remove(dirname)
        for filename in filenames:
            file_path = current_path / filename
            if workspace._is_link(file_path) or not file_path.is_file():
                continue
            workspace._ensure_under(root, file_path, label="project file")
            entries.append((file_path.relative_to(root).as_posix(), file_path))
    entries.sort(key=lambda entry: entry[0])
    return entries


def _normalize_prior_files(
    prior_files: Any,
    meta: Mapping[str, Any],
) -> list[str]:
    items: list[Any]
    if prior_files is None:
        current_path = meta.get("current_path")
        if current_path and Path(current_path).is_dir():
            try:
                return [relative for relative, _ in _iter_regular_files(Path(current_path))]
            except (CodingPipelineError, ProjectWorkspaceError):
                return []
        return []
    if isinstance(prior_files, Mapping):
        items = list(prior_files.keys())
    elif isinstance(prior_files, (str, os.PathLike)):
        items = [prior_files]
    else:
        try:
            items = list(prior_files)
        except TypeError as exc:
            raise CodingPipelineError("prior_files must be a sequence or mapping") from exc

    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, Mapping):
            value = (
                item.get("relative_path")
                or item.get("path")
                or item.get("name")
            )
        else:
            value = item
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
        if not isinstance(value, str):
            raise CodingPipelineError("prior_files entries must be paths")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise CodingPipelineError("prior_files entries must not contain control characters")
        cleaned = value.replace("\\", "/").strip()
        if not cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
        if len(result) >= MAX_PROMPT_FILES:
            break
    return sorted(result)


def build_project_prompt(
    project: Mapping[str, Any] | str | os.PathLike[str],
    instruction: str,
    prior_files: Any = None,
) -> str:
    """Build a worker prompt for editing an existing project in place.

    The prompt reuses ``build_followup_prompt`` (project context, immutable
    version rules, no external deployment) and adds the existing file list and
    the manifest contract expected by :func:`commit_manifest_artifacts`.
    """

    meta = _resolve_project(project)
    base = build_followup_prompt(meta, instruction)
    files = _normalize_prior_files(prior_files, meta)
    if files:
        listing = "\n".join(f"- {path}" for path in files)
        if len(listing) > MAX_PROMPT_FILE_CHARS:
            listing = listing[:MAX_PROMPT_FILE_CHARS].rstrip() + "\n- ... (truncated)"
    else:
        listing = "- (no existing files recorded)"

    return (
        f"{base}\n\n"
        "Existing project files (current baseline):\n"
        f"{listing}\n\n"
        "Edit the existing files in place in a working copy of the current version, then "
        "return a JSON worker manifest with:\n"
        '- "ok" (boolean), "summary" (string), "spend" (object), "partial" (boolean), '
        '"partial_reason" (string or null) and "artifacts" (list).\n'
        '- Each artifact entry must include: "path" (absolute host path of the file), '
        '"relative_path" (POSIX path inside the project), "size" (bytes) and "sha256" '
        "(64 lowercase hex characters).\n"
        "- List every file that should exist in the new committed version, including "
        "unchanged files from the baseline; files omitted from the manifest are not part "
        "of the new version.\n"
        "- Only include safe, non-empty, non-credential project files. Never include "
        ".env files, keys, tokens, secrets or credentials.\n"
        "- Do not modify versions/, project.json or current. The pipeline commits a new "
        "immutable version from your manifest.\n"
        "- Run the relevant build/tests and report honestly what actually ran and whether "
        "it passed. Do not deploy or publish externally; that requires explicit owner "
        "approval.\n"
    )


def _is_text_file(relative_path: str) -> bool:
    return Path(relative_path).suffix.casefold() in _TEXT_SUFFIXES


def _decode_text(relative_path: str, data: bytes) -> str | None:
    if not _is_text_file(relative_path):
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _normalize_site_files(files: Any) -> tuple[dict[str, bytes], list[str]]:
    errors: list[str] = []
    loaded: dict[str, bytes] = {}
    folded: dict[str, str] = {}

    def add(raw_relative: Any, data: bytes) -> None:
        if isinstance(raw_relative, os.PathLike):
            raw_relative = os.fspath(raw_relative)
        try:
            relative = _normalize_relative_path(raw_relative, label="site path")
        except CodingPipelineError as exc:
            errors.append(str(exc))
            return
        key = relative.casefold()
        if key in folded:
            errors.append(f"duplicate site path: {relative}")
            return
        folded[key] = relative
        loaded[relative] = data

    if isinstance(files, Mapping):
        for raw_relative, value in files.items():
            if isinstance(value, Mapping) and ("content" in value or "data" in value):
                value = value.get("content", value.get("data"))
            if isinstance(value, (str, bytes, bytearray)):
                add(raw_relative, _content_bytes(value))
            else:
                errors.append(f"unsupported content for site file: {raw_relative}")
        return loaded, errors

    if isinstance(files, (str, os.PathLike)):
        path = Path(files)
        if workspace._is_link(path):
            errors.append("site directory must not be a symlink")
            return loaded, errors
        if not path.exists():
            errors.append("site input does not exist")
            return loaded, errors
        if not path.is_dir():
            errors.append("site input is not a directory")
            return loaded, errors
        try:
            root_path = path.resolve(strict=True)
        except (OSError, RuntimeError):
            errors.append("site input cannot be resolved")
            return loaded, errors
        for current, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
            current_path = Path(current)
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                dir_path = current_path / dirname
                if workspace._is_link(dir_path):
                    errors.append(
                        "symlink rejected in site: "
                        + dir_path.relative_to(path).as_posix()
                    )
                    dirnames.remove(dirname)
            for filename in filenames:
                file_path = current_path / filename
                relative = file_path.relative_to(path).as_posix()
                if workspace._is_link(file_path):
                    errors.append(f"symlink rejected in site: {relative}")
                    continue
                if not file_path.is_file():
                    errors.append(f"non-regular file rejected in site: {relative}")
                    continue
                try:
                    workspace._ensure_under(root_path, file_path, label="site file")
                    data = file_path.read_bytes()
                except (OSError, ProjectWorkspaceError):
                    errors.append(f"site file is unreadable: {relative}")
                    continue
                add(relative, data)
        return loaded, errors

    if isinstance(files, (bytes, bytearray)) or files is None:
        errors.append("site files must be a mapping, directory or sequence")
        return loaded, errors

    try:
        items = list(files)
    except TypeError:
        errors.append("site files must be a mapping, directory or sequence")
        return loaded, errors
    if not items:
        errors.append("site has no files")
        return loaded, errors

    raw_entries: list[tuple[Any, bytes | None, Path | None]] = []
    for item in items:
        if isinstance(item, Mapping):
            entry_relative: Any = (
                item.get("relative_path")
                or item.get("relative")
                or item.get("project_path")
            )
            if "content" in item or "data" in item:
                entry_content = item.get("content", item.get("data"))
                if entry_relative is None:
                    errors.append("inline site file is missing relative_path")
                    continue
                try:
                    inline_data = _content_bytes(entry_content)
                except ManifestError:
                    errors.append(f"unsupported content for site file: {entry_relative}")
                    continue
                raw_entries.append((entry_relative, inline_data, None))
            else:
                raw_path = item.get("path")
                if raw_path is None:
                    errors.append("site file entry is missing path")
                    continue
                entry_path = Path(raw_path)
                if entry_relative is None and not entry_path.is_absolute():
                    entry_relative = entry_path.as_posix()
                raw_entries.append((entry_relative, None, entry_path))
        elif isinstance(item, (str, os.PathLike)):
            entry_path = Path(item)
            entry_relative = None if entry_path.is_absolute() else entry_path.as_posix()
            raw_entries.append((entry_relative, None, entry_path))
        else:
            errors.append("unsupported site file entry")

    absolute_sources = [
        path
        for _, _, path in raw_entries
        if path is not None and path.is_absolute()
    ]
    base: Path | None = None
    if absolute_sources:
        try:
            base = _common_source_base(absolute_sources, None)
        except CodingPipelineError:
            base = None

    for candidate_relative, candidate_content, candidate_path in raw_entries:
        if candidate_content is not None:
            if not isinstance(candidate_relative, str) or not candidate_relative:
                errors.append("inline site file has no relative path")
                continue
            add(candidate_relative, candidate_content)
            continue
        assert candidate_path is not None
        if workspace._is_link(candidate_path):
            errors.append(f"symlink rejected in site: {candidate_path}")
            continue
        try:
            resolved = candidate_path.resolve(strict=True)
        except (OSError, RuntimeError):
            errors.append(f"site file is unavailable: {candidate_path}")
            continue
        if not resolved.is_file():
            errors.append(f"site file is not a regular file: {candidate_path}")
            continue
        if candidate_relative is None:
            if base is not None:
                try:
                    candidate_relative = candidate_path.relative_to(base).as_posix()
                except ValueError:
                    candidate_relative = candidate_path.name
            else:
                candidate_relative = candidate_path.name
        if not isinstance(candidate_relative, str) or not candidate_relative:
            errors.append(f"site file has no relative path: {candidate_path}")
            continue
        try:
            add(candidate_relative, resolved.read_bytes())
        except OSError:
            errors.append(f"site file is unreadable: {candidate_path}")
    return loaded, errors


def _parse_attributes(raw_attributes: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for match in _ATTR_RE.finditer(raw_attributes):
        name = match.group(1).casefold()
        value = match.group(2)
        if value is None:
            value = match.group(3)
        if value is None:
            value = match.group(4) or ""
        attributes[name] = value
    return attributes


def _extract_local_references(relative_path: str, text: str) -> list[tuple[str, str]]:
    references: list[tuple[str, str]] = []
    for match in _TAG_RE.finditer(text):
        tag = match.group(1).casefold()
        attributes = _parse_attributes(match.group(2))
        if tag == "link":
            rel_tokens = attributes.get("rel", "").casefold().split()
            if "stylesheet" not in rel_tokens:
                continue
            href = attributes.get("href")
            if href:
                references.append(("stylesheet", href))
        elif tag == "script":
            src = attributes.get("src")
            if src:
                references.append(("script", src))
    return references


def _resolve_local_reference(
    from_relative: str, raw_reference: str
) -> tuple[str | None, str | None]:
    reference = raw_reference.strip()
    if not reference:
        return None, None
    lowered = reference.casefold()
    if lowered.startswith("#"):
        return None, None
    if reference.startswith("//"):
        return None, None
    scheme_match = _SCHEME_RE.match(reference)
    if scheme_match:
        scheme = scheme_match.group(1).casefold()
        if scheme in _EXTERNAL_SCHEMES or scheme in _IGNORED_SCHEMES:
            return None, None
        return None, f"unsupported or local URL scheme in reference: {raw_reference}"

    without_fragment = reference.split("#", 1)[0].split("?", 1)[0]
    if not without_fragment:
        return None, None
    if "\\" in without_fragment:
        return None, f"backslash in local reference: {raw_reference}"
    unquoted = unquote(without_fragment)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in unquoted):
        return None, f"control character in local reference: {raw_reference}"
    if unquoted.startswith("/"):
        candidate = unquoted.lstrip("/")
    else:
        base_dir = posixpath.dirname(from_relative)
        candidate = posixpath.normpath(posixpath.join(base_dir, unquoted))
    if candidate in {"", "."} or candidate == ".." or candidate.startswith(("../", "/")):
        return None, f"local reference escapes the site root: {raw_reference}"
    try:
        relative = _normalize_relative_path(candidate, label="referenced asset")
    except CodingPipelineError as exc:
        return None, f"unsafe local reference {raw_reference!r}: {exc}"
    return relative, None


def _absolute_local_path_errors(relative_path: str, text: str) -> list[str]:
    errors: list[str] = []
    if _FILE_URL_RE.search(text):
        errors.append(f"absolute file URL in {relative_path}")
    scrubbed = _URL_STRIP_RE.sub("", text)
    for label, pattern in (
        ("Windows drive path", _WINDOWS_DRIVE_RE),
        ("UNC path", _UNC_PATH_RE),
        ("POSIX absolute path", _POSIX_LOCAL_RE),
        ("home-relative path", _HOME_DIR_RE),
    ):
        match = pattern.search(scrubbed)
        if match:
            errors.append(
                f"{label} in {relative_path}: {match.group(0).strip()}"
            )
    return errors


def validate_static_site(files: Any) -> dict[str, Any]:
    """Validate a static site snapshot and return a report on success.

    ``files`` may be a mapping of relative paths to text/bytes, a directory, or
    a sequence of site file paths / manifest entries.  The site must contain a
    non-empty root ``index.html``, every referenced local stylesheet/script
    must exist and be non-empty, every file must be non-empty and no text
    asset may contain an absolute local filesystem path.  Invalid sites raise
    :class:`StaticSiteValidationError` with ``.errors`` and ``.report``.
    """

    loaded, errors = _normalize_site_files(files)
    if not loaded and not errors:
        errors.append("site has no files")

    for relative, data in sorted(loaded.items()):
        if len(data) == 0:
            errors.append(f"empty file: {relative}")
            continue
        text = _decode_text(relative, data)
        if text is not None and not text.strip():
            errors.append(f"empty file: {relative}")

    if "index.html" not in loaded:
        errors.append("index.html is missing from the site root")

    for relative, data in sorted(loaded.items()):
        text = _decode_text(relative, data)
        if text is None:
            continue
        errors.extend(_absolute_local_path_errors(relative, text))

    references: list[dict[str, Any]] = []
    for relative in sorted(loaded):
        if Path(relative).suffix.casefold() not in {".html", ".htm"}:
            continue
        text = _decode_text(relative, loaded[relative])
        if text is None:
            continue
        for kind, raw_reference in _extract_local_references(relative, text):
            target, problem = _resolve_local_reference(relative, raw_reference)
            if problem is not None:
                errors.append(f"{problem} (from {relative})")
                continue
            if target is None:
                continue
            exists = target in loaded
            entry: dict[str, Any] = {
                "from": relative,
                "kind": kind,
                "reference": raw_reference,
                "path": target,
                "exists": exists,
            }
            if exists:
                entry["size"] = len(loaded[target])
                if len(loaded[target]) == 0:
                    errors.append(
                        f"empty referenced {kind} asset: {target} (from {relative})"
                    )
            else:
                errors.append(
                    f"missing referenced local {kind} asset: {target} (from {relative})"
                )
            references.append(entry)

    if errors:
        unique_errors = list(dict.fromkeys(errors))
        raise StaticSiteValidationError(unique_errors)

    return {
        "schema": STATIC_SITE_SCHEMA,
        "ok": True,
        "index": "index.html",
        "files": sorted(loaded),
        "assets": sorted(
            {entry["path"] for entry in references if entry.get("exists")}
        ),
        "references": references,
        "total_bytes": sum(len(data) for data in loaded.values()),
    }


def build_preview_plan(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return a local static preview and zip plan for the current version.

    The plan is descriptive only: it starts no server, writes no zip and never
    deploys.  Public or external deployment is explicitly excluded and marked
    as requiring owner approval.
    """

    meta = _resolve_project(project, root=root)
    current = meta.get("current_version")
    current_path = meta.get("current_path")
    if current is None or not current_path:
        raise CodingPipelineError("project has no committed version to preview")

    version_path = Path(current_path)
    entries = _iter_regular_files(version_path)
    files: list[dict[str, Any]] = [
        {
            "relative_path": relative,
            "size": path.stat().st_size,
            "sha256": workspace._sha256_file(path),
        }
        for relative, path in entries
    ]
    total_bytes = sum(int(item["size"]) for item in files)
    index_present = any(item["relative_path"] == "index.html" for item in files)

    validation: dict[str, Any] | None = None
    if index_present:
        try:
            report = validate_static_site(version_path)
            validation = {
                "ok": True,
                "errors": [],
                "assets": report["assets"],
                "references": report["references"],
            }
        except StaticSiteValidationError as exc:
            validation = {"ok": False, "errors": list(exc.errors)}

    project_dir = Path(meta["path"])
    preview_dir = project_dir / "previews"
    zip_name = f"{meta['project_id']}-v{current}.zip"
    zip_destination = preview_dir / zip_name
    preview_url = "http://127.0.0.1:8000/" if index_present else None
    preview_command = (
        [
            sys.executable,
            "-m",
            "http.server",
            "8000",
            "--bind",
            "127.0.0.1",
            "--directory",
            str(version_path),
        ]
        if index_present
        else None
    )

    return {
        "schema": PREVIEW_PLAN_SCHEMA,
        "project_id": meta["project_id"],
        "owner_key": meta["owner_key"],
        "title": meta["title"],
        "version": current,
        "sequence": current,
        "source_path": str(version_path),
        "files": files,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "local_only": True,
        "public_deployment": False,
        "approval_required_for_public_deployment": True,
        "preview": {
            "mode": "local_static",
            "available": index_present,
            "root": str(version_path),
            "entry": "index.html" if index_present else None,
            "host": "127.0.0.1",
            "port": 8000,
            "url": preview_url,
            "command": preview_command,
            "loopback_only": True,
            "validation": validation,
        },
        "zip": {
            "filename": zip_name,
            "destination": str(zip_destination),
            "root": str(version_path),
            "compression": "deflate",
            "entries": [item["relative_path"] for item in files],
            "total_bytes": total_bytes,
            "write_now": False,
        },
        "deployment": {
            "public": False,
            "external": False,
            "performed": False,
            "requires_owner_approval": True,
            "note": (
                "Local preview/zip plan only. Public publishing or external deployment "
                "requires explicit owner approval and is not performed by this module."
            ),
        },
    }


__all__ = [
    "PIPELINE_SCHEMA",
    "PREVIEW_PLAN_SCHEMA",
    "STATIC_SITE_SCHEMA",
    "CodingPipelineError",
    "ManifestError",
    "StaticSiteValidationError",
    "UnsafeArtifactError",
    "build_preview_plan",
    "build_project_prompt",
    "commit_manifest_artifacts",
    "validate_static_site",
]
