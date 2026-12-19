"""Owner-scoped persistent coding projects with immutable versions.

Layout (stdlib only, no network)::

    <root>/<owner_key>/<project_id>/
        project.json          # metadata: schema, owner, title, versions, current
        current               # text pointer to the active version sequence
        versions/<n>/         # immutable copy of a verified project state
        .staging/             # temporary working copies from begin_version()

The root defaults to ``data/projects`` (or ``$SAHAYAK_DATA_ROOT/projects``)
and is configurable per call.  Project ids and owner keys are validated as
single safe path segments; every filesystem operation verifies that it stays
inside the configured root, that no component is a symlink/junction and that
source trees never carry credential-like names into persistent storage.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_SCHEMA = "sahayak.phase07.project.v1"
DEFAULT_PROJECTS_ROOT = Path("data/projects")
DATA_ROOT_ENV = "SAHAYAK_DATA_ROOT"

_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,46}[a-z0-9]$")
_MAX_TITLE_LEN = 200
_MAX_INSTRUCTION_LEN = 8000
_MAX_LOCK_WAIT = 10.0

_SENSITIVE_EXACT = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "authorized_keys",
        "known_hosts",
        "credential",
        "credentials",
        "secret",
        "secrets",
        "token",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "private_key",
    }
)
_SENSITIVE_PREFIXES = (
    "credential",
    "credentials",
    "secret",
    "secrets",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "password",
    "passwd",
    "private_key",
    "private-key",
)
_SENSITIVE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".token",
    ".secret",
    ".credentials",
    ".env",
    ".kdbx",
)
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg"})
_WINDOWS_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL"})
_WINDOWS_RESERVED_RE = re.compile(r"^(COM|LPT)[1-9]$")


class ProjectWorkspaceError(ValueError):
    """Base error for invalid or unsafe project workspace operations."""


class ProjectPathError(ProjectWorkspaceError):
    """A path escaped the project root, was absolute/traversing, or was a link."""


class ProjectNotFoundError(ProjectWorkspaceError):
    """The requested project, version or source directory does not exist."""


class ProjectExistsError(ProjectWorkspaceError):
    """A project or version already exists and must not be overwritten."""


class VersionExistsError(ProjectExistsError):
    """An immutable version already exists and must never be overwritten."""


class ProjectCorruptError(ProjectWorkspaceError):
    """project.json or the version metadata on disk is invalid."""


def _utcnow() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(callable(is_junction) and is_junction())
    except OSError:
        return True


def _is_windows_reserved(name: str) -> bool:
    stem = name.split(".", 1)[0].upper()
    return stem in _WINDOWS_RESERVED or bool(_WINDOWS_RESERVED_RE.fullmatch(stem))


def _is_credential_name(name: str) -> bool:
    lowered = name.strip().casefold()
    if not lowered or lowered in {".", ".."}:
        return False
    if lowered == ".env" or lowered.startswith(".env."):
        return True
    if lowered in _SENSITIVE_EXACT or lowered in _SENSITIVE_DIRS:
        return True
    if lowered.endswith(_SENSITIVE_SUFFIXES):
        return True
    trimmed = lowered.lstrip(".")
    if trimmed != lowered:
        if trimmed in _SENSITIVE_EXACT or trimmed in _SENSITIVE_DIRS:
            return True
        if trimmed.endswith(_SENSITIVE_SUFFIXES):
            return True
    for prefix in _SENSITIVE_PREFIXES:
        if lowered == prefix or lowered.startswith((prefix + ".", prefix + "-", prefix + "_")):
            return True
    return False


def _resolve_root(root: str | os.PathLike[str] | None) -> Path:
    if root is None:
        env_base = os.environ.get(DATA_ROOT_ENV, "").strip()
        candidate = Path(env_base) / "projects" if env_base else DEFAULT_PROJECTS_ROOT
    else:
        raw = os.fspath(root)
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ProjectPathError("project store root is invalid")
        candidate = Path(raw)
    try:
        candidate = candidate.expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ProjectPathError("project store root cannot be resolved") from exc
    return resolved


def _validate_owner_key(owner_key: str) -> str:
    if not isinstance(owner_key, str):
        raise ProjectPathError("owner_key must be a string")
    if not owner_key or owner_key != owner_key.strip():
        raise ProjectPathError("owner_key must not be empty or padded")
    if any(bad in owner_key for bad in ("/", "\\", "\x00", ":")):
        raise ProjectPathError("owner_key must be a single path segment")
    if owner_key in {".", ".."} or owner_key.startswith("."):
        raise ProjectPathError("owner_key must not be a relative or hidden name")
    if not _OWNER_RE.fullmatch(owner_key):
        raise ProjectPathError("owner_key contains unsupported characters")
    if _is_credential_name(owner_key):
        raise ProjectPathError("owner_key looks credential-like and is rejected")
    return owner_key


def _validate_project_id(project_id: str) -> str:
    if not isinstance(project_id, str):
        raise ProjectPathError("project_id must be a string")
    if not project_id or project_id != project_id.strip():
        raise ProjectPathError("project_id must not be empty or padded")
    if any(bad in project_id for bad in ("/", "\\", "\x00", ":")):
        raise ProjectPathError("project_id must be a single path segment")
    if project_id in {".", ".."} or project_id.startswith("."):
        raise ProjectPathError("project_id must not be a relative or hidden name")
    if not _PROJECT_ID_RE.fullmatch(project_id):
        raise ProjectPathError(
            "project_id must be 3-48 lowercase ASCII letters, digits or hyphens"
        )
    if _is_credential_name(project_id):
        raise ProjectPathError("project_id looks credential-like and is rejected")
    if _is_windows_reserved(project_id):
        raise ProjectPathError("project_id is a reserved name")
    return project_id


def _validate_title(title: str) -> str:
    if not isinstance(title, str):
        raise ProjectWorkspaceError("title must be a string")
    cleaned = title.strip()
    if not cleaned:
        raise ProjectWorkspaceError("title is required")
    if len(cleaned) > _MAX_TITLE_LEN:
        raise ProjectWorkspaceError(f"title must be at most {_MAX_TITLE_LEN} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ProjectWorkspaceError("title must not contain control characters")
    return cleaned


def _ensure_under(base: Path, target: Path, *, label: str = "path") -> Path:
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ProjectPathError(f"{label} cannot be resolved") from exc
    if resolved != base and not resolved.is_relative_to(base):
        raise ProjectPathError(f"{label} escapes the project root")
    return resolved


def _assert_no_links_between(root: Path, target: Path) -> None:
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise ProjectPathError("project path escapes the project root") from exc
    current = root
    for part in relative.parts:
        current = current / part
        if _is_link(current):
            raise ProjectPathError(f"symlink or junction rejected: {current.name}")


def _project_path(
    owner_key: str, project_id: str, root: str | os.PathLike[str] | None
) -> Path:
    owner = _validate_owner_key(owner_key)
    pid = _validate_project_id(project_id)
    root_path = _resolve_root(root)
    candidate = root_path / owner / pid
    _assert_no_links_between(root_path, candidate)
    resolved = _ensure_under(root_path, candidate, label="project directory")
    if resolved.exists() and not resolved.is_dir():
        raise ProjectPathError("project path is not a directory")
    return resolved


def project_dir(
    owner_key: str, project_id: str, root: str | os.PathLike[str] | None = None
) -> Path:
    """Return the validated absolute directory for an owner-scoped project."""

    return _project_path(owner_key, project_id, root)


def _versions_dir(project_path: Path) -> Path:
    versions_dir = project_path / "versions"
    if _is_link(versions_dir):
        raise ProjectPathError("versions directory must not be a symlink")
    if versions_dir.exists() and not versions_dir.is_dir():
        raise ProjectPathError("versions path is not a directory")
    return versions_dir


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


@contextmanager
def _project_lock(project_path: Path) -> Iterator[None]:
    lock_path = project_path / ".project.lock"
    deadline = time.monotonic() + _MAX_LOCK_WAIT
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd: int | None = None
    while True:
        try:
            fd = os.open(lock_path, flags, 0o600)
            break
        except FileExistsError:
            if _is_link(lock_path):
                raise ProjectPathError("project lock path must not be a symlink") from None
            if time.monotonic() >= deadline:
                raise ProjectWorkspaceError("timed out waiting for the project lock") from None
            time.sleep(0.05)
        except OSError as exc:
            raise ProjectWorkspaceError("could not acquire the project lock") from exc
    try:
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _coerce_sequence(value: Any, *, field: str = "version sequence") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProjectCorruptError(f"{field} must be a positive integer")
    return value


def _normalize_meta(
    data: Any,
    project_path: Path,
    *,
    expected_owner: str | None = None,
    expected_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ProjectCorruptError("project.json must contain a JSON object")
    if data.get("schema") != PROJECT_SCHEMA:
        raise ProjectCorruptError("project.json has an unexpected schema")
    owner_key = data.get("owner_key")
    project_id = data.get("project_id")
    if not isinstance(owner_key, str) or not owner_key:
        raise ProjectCorruptError("project.json is missing owner_key")
    if not isinstance(project_id, str) or not project_id:
        raise ProjectCorruptError("project.json is missing project_id")
    if expected_owner is not None and owner_key != expected_owner:
        raise ProjectCorruptError("project.json owner_key does not match the requested owner")
    if expected_id is not None and project_id != expected_id:
        raise ProjectCorruptError("project.json project_id does not match the requested project")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ProjectCorruptError("project.json is missing title")
    created_at = data.get("created_at")
    updated_at = data.get("updated_at")
    if not isinstance(created_at, str) or not isinstance(updated_at, str):
        raise ProjectCorruptError("project.json is missing timestamps")

    raw_versions = data.get("versions", [])
    if not isinstance(raw_versions, list):
        raise ProjectCorruptError("project.json versions must be a list")
    versions: list[dict[str, Any]] = []
    seen: set[int] = set()
    versions_dir = project_path / "versions"
    for item in raw_versions:
        if not isinstance(item, dict):
            raise ProjectCorruptError("project.json version entries must be objects")
        seq = _coerce_sequence(item.get("sequence", item.get("version")))
        if seq in seen:
            raise ProjectCorruptError("project.json contains duplicate version sequences")
        seen.add(seq)
        entry = dict(item)
        entry["sequence"] = seq
        entry["version"] = seq
        entry["path"] = str(versions_dir / str(seq))
        versions.append(entry)
    versions.sort(key=lambda entry: entry["sequence"])

    current = data.get("current_version")
    if current is not None:
        current = _coerce_sequence(current, field="current_version")
        if current not in seen:
            raise ProjectCorruptError("project.json current_version is not in versions")

    normalized = dict(data)
    normalized["versions"] = versions
    normalized["current_version"] = current
    return normalized


def _read_project_json(
    project_path: Path,
    *,
    expected_owner: str | None = None,
    expected_id: str | None = None,
) -> dict[str, Any]:
    meta_path = project_path / "project.json"
    if _is_link(meta_path):
        raise ProjectPathError("project.json must not be a symlink")
    if not meta_path.is_file():
        raise ProjectNotFoundError("project.json does not exist")
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProjectCorruptError("project.json could not be read") from exc
    return _normalize_meta(
        raw,
        project_path,
        expected_owner=expected_owner,
        expected_id=expected_id,
    )


def _read_current_pointer(project_path: Path, meta_current: int | None) -> int | None:
    pointer = project_path / "current"
    if not pointer.exists() and not _is_link(pointer):
        return meta_current
    if _is_link(pointer):
        raise ProjectPathError("current pointer must not be a symlink")
    if not pointer.is_file():
        raise ProjectCorruptError("current pointer is not a regular file")
    try:
        raw = pointer.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ProjectCorruptError("current pointer could not be read") from exc
    if not raw or raw == "0":
        return meta_current
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ProjectCorruptError("current pointer is not an integer") from exc
    if parsed < 1:
        raise ProjectCorruptError("current pointer must be a positive sequence")
    if meta_current is not None and parsed != meta_current:
        raise ProjectCorruptError("current pointer disagrees with project.json")
    return parsed


def _write_current_pointer(project_path: Path, sequence: int | None) -> None:
    value = f"{sequence}\n" if sequence is not None else "0\n"
    _atomic_write_text(project_path / "current", value)


def _write_project_json(project_path: Path, meta: Mapping[str, Any]) -> None:
    payload = dict(meta)
    payload.pop("path", None)
    payload.pop("project_dir", None)
    # Version entries in project.json are stored without transient path fields.
    payload["versions"] = [
        {key: value for key, value in entry.items() if key != "path"}
        for entry in payload.get("versions", [])
    ]
    text = json.dumps(payload, indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    _atomic_write_text(project_path / "project.json", text)


def _slugify_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    slug = slug[:48].strip("-")
    if len(slug) < 3:
        slug = "project" if not slug else f"project-{slug}"[:48].strip("-")
    if not slug or not _PROJECT_ID_RE.fullmatch(slug):
        slug = "project"
    if _is_credential_name(slug) or _is_windows_reserved(slug):
        slug = ("project-" + slug)[:48].strip("-")
        if not _PROJECT_ID_RE.fullmatch(slug):
            slug = "project"
    return slug


def _candidate_slug(base: str, number: int) -> str:
    if number <= 1:
        return base
    suffix = f"-{number}"
    return base[: 48 - len(suffix)].rstrip("-") + suffix


def create_project(
    owner_key: str,
    title: str,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Create a new persistent project and return its metadata plus path."""

    owner = _validate_owner_key(owner_key)
    cleaned_title = _validate_title(title)
    root_path = _resolve_root(root)
    try:
        if root_path.exists() and not root_path.is_dir():
            raise ProjectPathError("project store root is not a directory")
        root_path.mkdir(parents=True, exist_ok=True)
        owner_dir = root_path / owner
        if _is_link(owner_dir):
            raise ProjectPathError("owner directory must not be a symlink")
        if owner_dir.exists() and not owner_dir.is_dir():
            raise ProjectPathError("owner path is not a directory")
        owner_dir.mkdir(exist_ok=True)
    except ProjectWorkspaceError:
        raise
    except OSError as exc:
        raise ProjectWorkspaceError("could not prepare the project store") from exc

    base_slug = _slugify_title(cleaned_title)
    project_path: Path | None = None
    project_id: str | None = None
    for number in range(1, 1000):
        candidate = _candidate_slug(base_slug, number)
        try:
            candidate = _validate_project_id(candidate)
        except ProjectPathError:
            candidate = _slugify_title(candidate)
        target = owner_dir / candidate
        if _is_link(target):
            raise ProjectPathError("project directory must not be a symlink")
        if target.exists():
            continue
        try:
            os.mkdir(target)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ProjectWorkspaceError("could not create the project directory") from exc
        project_path = _ensure_under(root_path, target, label="project directory")
        project_id = candidate
        break
    if project_path is None or project_id is None:
        raise ProjectExistsError("could not allocate a unique project id")

    now = _utcnow()
    meta: dict[str, Any] = {
        "schema": PROJECT_SCHEMA,
        "project_id": project_id,
        "owner_key": owner,
        "title": cleaned_title,
        "created_at": now,
        "updated_at": now,
        "current_version": None,
        "versions": [],
    }
    try:
        _versions_dir(project_path).mkdir(exist_ok=True)
        _write_project_json(project_path, meta)
        _write_current_pointer(project_path, None)
    except BaseException:
        shutil.rmtree(project_path, ignore_errors=True)
        raise

    result = dict(meta)
    result["path"] = str(project_path)
    result["project_dir"] = str(project_path)
    result["current_path"] = None
    return result


def load_project(
    owner_key: str,
    project_id: str,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Load validated project metadata for an owner."""

    owner = _validate_owner_key(owner_key)
    pid = _validate_project_id(project_id)
    project_path = _project_path(owner, pid, root)
    if not project_path.exists():
        raise ProjectNotFoundError("project does not exist")
    meta = _read_project_json(project_path, expected_owner=owner, expected_id=pid)
    current = _read_current_pointer(project_path, meta.get("current_version"))
    meta["current_version"] = current
    meta["path"] = str(project_path)
    meta["project_dir"] = str(project_path)
    meta["current_path"] = (
        str(project_path / "versions" / str(current)) if current is not None else None
    )
    return meta


def list_versions(
    owner_key: str,
    project_id: str,
    root: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return committed versions in ascending sequence order."""

    project = load_project(owner_key, project_id, root)
    project_path = Path(project["path"])
    versions_dir = _versions_dir(project_path)
    result: list[dict[str, Any]] = []
    for entry in project["versions"]:
        sequence = entry["sequence"]
        version_path = versions_dir / str(sequence)
        _ensure_under(project_path, version_path, label="version directory")
        if _is_link(version_path):
            raise ProjectPathError("version directory must not be a symlink")
        if version_path.exists() and not version_path.is_dir():
            raise ProjectCorruptError("version path is not a directory")
        result.append(dict(entry))
    return result


def _existing_version_sequences(meta: Mapping[str, Any], versions_dir: Path) -> set[int]:
    sequences = {int(entry["sequence"]) for entry in meta.get("versions", [])}
    if versions_dir.is_dir():
        for child in versions_dir.iterdir():
            if _is_link(child):
                raise ProjectPathError("version entries must not be symlinks")
            if child.is_dir() and child.name.isdigit():
                value = int(child.name)
                if value >= 1:
                    sequences.add(value)
    return sequences


def _next_sequence(meta: Mapping[str, Any], versions_dir: Path) -> int:
    return max(_existing_version_sequences(meta, versions_dir), default=0) + 1


def begin_version(
    owner_key: str,
    project_id: str,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Allocate the next version sequence and a fresh staging directory."""

    owner = _validate_owner_key(owner_key)
    pid = _validate_project_id(project_id)
    project_path = _project_path(owner, pid, root)
    if not project_path.exists():
        raise ProjectNotFoundError("project does not exist")
    versions_dir = _versions_dir(project_path)
    with _project_lock(project_path):
        meta = _read_project_json(project_path, expected_owner=owner, expected_id=pid)
        sequence = _next_sequence(meta, versions_dir)
    staging_root = project_path / ".staging"
    if _is_link(staging_root):
        raise ProjectPathError("staging directory must not be a symlink")
    if staging_root.exists() and not staging_root.is_dir():
        raise ProjectPathError("staging path is not a directory")
    staging_root.mkdir(exist_ok=True)
    staging = staging_root / f"v{sequence}-{uuid.uuid4().hex[:8]}"
    _ensure_under(project_path, staging, label="staging directory")
    staging.mkdir()
    return {
        "project_id": pid,
        "owner_key": owner,
        "sequence": sequence,
        "version": sequence,
        "staging_path": str(staging),
        "project_dir": str(project_path),
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_source_tree(source: Path, destination: Path) -> tuple[int, str]:
    """Copy regular files from source into destination, rejecting unsafe entries."""

    try:
        source_resolved = source.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ProjectPathError("source directory cannot be resolved") from exc
    if _is_link(source):
        raise ProjectPathError("source directory must not be a symlink")
    if not source_resolved.is_dir():
        raise ProjectPathError("source must be a directory")

    tree_digest = hashlib.sha256()
    file_count = 0
    for current, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
        current_path = Path(current)
        dirnames.sort()
        filenames.sort()
        rel_dir = current_path.relative_to(source)
        for dirname in list(dirnames):
            src_dir = current_path / dirname
            if _is_link(src_dir):
                raise ProjectPathError(f"symlink rejected in source tree: {dirname}")
            if _is_credential_name(dirname):
                raise ProjectPathError(f"credential-like name rejected in source: {dirname}")
            dst_dir = destination / rel_dir / dirname
            _ensure_under(destination, dst_dir, label="copied directory")
            dst_dir.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src_file = current_path / filename
            if _is_link(src_file):
                raise ProjectPathError(f"symlink rejected in source tree: {filename}")
            if _is_credential_name(filename):
                raise ProjectPathError(f"credential-like name rejected in source: {filename}")
            if not src_file.is_file():
                raise ProjectPathError(f"only regular files can be committed: {filename}")
            try:
                resolved_file = src_file.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ProjectPathError("source file cannot be resolved") from exc
            if resolved_file != source_resolved and not resolved_file.is_relative_to(
                source_resolved
            ):
                raise ProjectPathError("source file escapes the source directory")
            dst_file = destination / rel_dir / filename
            _ensure_under(destination, dst_file, label="copied file")
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            file_hash = _sha256_file(dst_file)
            size = dst_file.stat().st_size
            rel_posix = (rel_dir / filename).as_posix()
            tree_digest.update(f"{rel_posix}\0{size}\0{file_hash}\n".encode())
            file_count += 1
    return file_count, tree_digest.hexdigest()


def _resolve_source(
    source_dir: str | os.PathLike[str],
    project_path: Path,
) -> Path:
    try:
        raw = os.fspath(source_dir)
    except TypeError as exc:
        raise ProjectPathError("source_dir must be a path") from exc
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ProjectPathError("source_dir is invalid")
    source = Path(raw)
    if _is_link(source):
        raise ProjectPathError("source directory must not be a symlink")
    if not source.exists():
        raise ProjectNotFoundError("source directory does not exist")
    if not source.is_dir():
        raise ProjectPathError("source must be a directory")
    try:
        resolved = source.resolve(strict=True)
        project_resolved = project_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ProjectPathError("source directory cannot be resolved") from exc
    if resolved == project_resolved or project_resolved.is_relative_to(resolved):
        raise ProjectPathError("source must not be or contain the project directory")
    versions_dir = project_resolved / "versions"
    if resolved == versions_dir or resolved.is_relative_to(versions_dir):
        raise ProjectPathError("source must not be inside the versions directory")
    return resolved


def commit_version(
    owner_key: str,
    project_id: str,
    source_dir: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    message: str | None = None,
    sequence: int | None = None,
) -> dict[str, Any]:
    """Atomically copy ``source_dir`` into ``versions/<n>`` without overwriting."""

    owner = _validate_owner_key(owner_key)
    pid = _validate_project_id(project_id)
    project_path = _project_path(owner, pid, root)
    if not project_path.exists():
        raise ProjectNotFoundError("project does not exist")
    if message is not None:
        if not isinstance(message, str):
            raise ProjectWorkspaceError("message must be a string")
        message = message.strip()[:500] or None
    if sequence is not None:
        sequence = _coerce_sequence(sequence, field="sequence")

    source = _resolve_source(source_dir, project_path)
    versions_dir = _versions_dir(project_path)
    temp_dir: Path | None = None
    target: Path | None = None
    committed_target = False

    with _project_lock(project_path):
        meta = _read_project_json(project_path, expected_owner=owner, expected_id=pid)
        try:
            versions_dir.mkdir(exist_ok=True)
        except OSError as exc:
            raise ProjectWorkspaceError("could not create versions directory") from exc
        if _is_link(versions_dir):
            raise ProjectPathError("versions directory must not be a symlink")
        if not versions_dir.is_dir():
            raise ProjectPathError("versions path is not a directory")

        if sequence is None:
            chosen = _next_sequence(meta, versions_dir)
        else:
            chosen = sequence
            existing = _existing_version_sequences(meta, versions_dir)
            if chosen in existing:
                raise VersionExistsError(f"version {chosen} already exists")
        target = versions_dir / str(chosen)
        _ensure_under(project_path, target, label="version directory")
        if _is_link(target) or target.exists():
            raise VersionExistsError(f"version {chosen} already exists")

        try:
            temp_dir = Path(
                tempfile.mkdtemp(prefix=f".tmp-{chosen}-", dir=str(versions_dir))
            )
            files, tree_sha = _copy_source_tree(source, temp_dir)
            if _is_link(target) or target.exists():
                raise VersionExistsError(f"version {chosen} already exists")
            try:
                os.rename(temp_dir, target)
            except OSError as exc:
                if target.exists():
                    raise VersionExistsError(f"version {chosen} already exists") from exc
                raise ProjectWorkspaceError("could not finalize the version directory") from exc
            temp_dir = None
            committed_target = True

            entry: dict[str, Any] = {
                "sequence": chosen,
                "version": chosen,
                "created_at": _utcnow(),
                "message": message,
                "files": files,
                "sha256": tree_sha,
            }
            updated = dict(meta)
            updated_versions = [dict(item) for item in meta["versions"]]
            updated_versions.append(entry)
            updated_versions.sort(key=lambda item: item["sequence"])
            updated["versions"] = updated_versions
            updated["current_version"] = chosen
            updated["updated_at"] = _utcnow()
            _write_project_json(project_path, updated)
            _write_current_pointer(project_path, chosen)
        except BaseException:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
            if committed_target and target is not None:
                shutil.rmtree(target, ignore_errors=True)
            raise

    # Remove the temporary staging directory created by begin_version, if used.
    staging_root = project_path / ".staging"
    if source.is_relative_to(staging_root):
        shutil.rmtree(source, ignore_errors=True)
        try:
            staging_root.rmdir()
        except OSError:
            pass

    result = dict(entry)
    result["path"] = str(target)
    result["project_id"] = pid
    result["owner_key"] = owner
    result["project_dir"] = str(project_path)
    return result


def _prompt_project_context(project: Mapping[str, Any] | str | os.PathLike[str]) -> dict[str, Any]:
    if isinstance(project, Mapping):
        project_id = project.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ProjectWorkspaceError("project metadata is missing project_id")
        title = project.get("title") or project_id
        path = project.get("path") or project.get("project_dir")
        if path is None:
            raise ProjectWorkspaceError("project metadata is missing its path")
        current = project.get("current_version")
        current_path = project.get("current_path")
        versions = project.get("versions") or []
        sequences = sorted(
            int(entry["sequence"])
            for entry in versions
            if isinstance(entry, Mapping) and isinstance(entry.get("sequence"), int)
        )
        return {
            "project_id": project_id,
            "title": str(title),
            "path": str(path),
            "current_version": current,
            "current_path": str(current_path) if current_path else None,
            "sequences": sequences,
        }
    try:
        raw = os.fspath(project)
    except TypeError as exc:
        raise ProjectWorkspaceError("project must be metadata or a project directory") from exc
    project_path = Path(raw)
    if not project_path.is_dir():
        raise ProjectNotFoundError("project directory does not exist")
    meta = _read_project_json(project_path)
    current = meta.get("current_version")
    return {
        "project_id": meta["project_id"],
        "title": meta["title"],
        "path": str(project_path),
        "current_version": current,
        "current_path": (
            str(project_path / "versions" / str(current)) if current is not None else None
        ),
        "sequences": [entry["sequence"] for entry in meta["versions"]],
    }


def build_followup_prompt(
    project: Mapping[str, Any] | str | os.PathLike[str],
    instruction: str,
) -> str:
    """Build a worker prompt for a follow-up edit of an existing project."""

    context = _prompt_project_context(project)
    if not isinstance(instruction, str):
        raise ProjectWorkspaceError("instruction must be a string")
    cleaned = instruction.strip()
    if not cleaned:
        raise ProjectWorkspaceError("instruction is required")
    if len(cleaned) > _MAX_INSTRUCTION_LEN:
        cleaned = cleaned[:_MAX_INSTRUCTION_LEN]

    current = context["current_version"]
    current_path = context["current_path"]
    sequences = context["sequences"]
    if current is not None and current_path:
        current_line = f"Current committed version: {current} (immutable snapshot at {current_path})"
    else:
        current_line = "Current committed version: none yet"
    versions_line = (
        "Committed versions: " + ", ".join(str(seq) for seq in sequences)
        if sequences
        else "Committed versions: none yet"
    )

    return (
        "You are continuing an existing Sahayak coding project. Edit the existing files in place; "
        "do not create a new project and do not start over from scratch.\n\n"
        f"Project: {context['title']} (project_id: {context['project_id']})\n"
        f"Project directory: {context['path']}\n"
        f"{current_line}\n"
        f"{versions_line}\n\n"
        "Owner follow-up instruction:\n"
        f"{cleaned}\n\n"
        "Rules:\n"
        "- Work inside the existing project directory and edit the existing files in place, "
        "preserving the existing stack, structure and working behavior unless the instruction "
        "explicitly changes them.\n"
        "- Use the current committed version as the baseline; if you need a working copy, copy "
        "it out of versions/ and edit that copy.\n"
        "- Preserve all version history: never modify, delete, move or overwrite anything under "
        "versions/, project.json or the current pointer. Changes are saved only as a new "
        "version through the version commit flow.\n"
        "- Do not create or copy credentials, secrets, keys or .env files into the project.\n"
        "- After the changes, run the relevant build/tests and report changed files and "
        "verification results.\n"
        "- Do not deploy or publish externally; that requires explicit owner approval.\n"
    )
