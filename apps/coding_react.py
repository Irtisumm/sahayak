"""Advanced coding support: project detection, safe npm plans and local previews.

This module extends the static-site coding pipeline with generic support for
React/Vite frontends and backend projects while staying standard-library only:

* :func:`detect_project_type` classifies a project as ``static``, ``react`` or
  ``backend`` from files, ``package.json`` metadata and framework markers.
* :func:`build_npm_command_plan` produces a bounded, project-local npm command
  plan (``npm install``, ``npm run build``, ``npm test``) with ``shell=False``,
  no global installs, no package arguments and a sanitised environment.
* :func:`execute_command_plan` runs a plan through an injectable runner (the
  default runner uses ``subprocess.run(..., shell=False, timeout=...)``) and
  parses install/build/test results honestly, including failures and timeouts.
* :func:`build_preview_plan` describes a local-only Vite/React preview or a
  backend startup + loopback health check.  It never starts a server, writes
  files, opens sockets or deploys.
* :func:`run_backend_health_check` performs a loopback-only GET with an
  injectable opener for tests; non-loopback targets are rejected.
* :func:`build_followup_prompt` extends the workspace follow-up prompt with
  project-type guidance while preserving all immutable versions.

No public deployment is performed or authorised by any function here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from apps import coding_pipeline
from apps.project_workspace import ProjectWorkspaceError, load_project

DETECTION_SCHEMA = "sahayak.phase07.project_detection.v1"
COMMAND_PLAN_SCHEMA = "sahayak.phase07.npm_command_plan.v1"
COMMAND_RESULT_SCHEMA = "sahayak.phase07.command_result.v1"
PREVIEW_PLAN_SCHEMA = "sahayak.phase07.react_preview_plan.v1"
HEALTH_CHECK_SCHEMA = "sahayak.phase07.health_check.v1"

DEFAULT_TIMEOUT_SECONDS = 300
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 1800
MAX_OUTPUT_CHARS = 12_000
MAX_ERROR_LINES = 20
MAX_WARNING_LINES = 10
MAX_SCAN_FILES = 5000
MAX_DETECTION_FILES = 500
MAX_TEXT_FILE_BYTES = 256 * 1024
MAX_INLINE_LISTING = 200

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".next",
        "dist",
        "build",
        "coverage",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".staging",
        "previews",
        ".sahayak",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".turbo",
    }
)

_REACT_DEPS = frozenset(
    {"react", "react-dom", "next", "react-scripts", "@vitejs/plugin-react", "preact"}
)
_NODE_BACKEND_DEPS = frozenset(
    {
        "express",
        "fastify",
        "koa",
        "hapi",
        "@hapi/hapi",
        "@nestjs/core",
        "restify",
        "hono",
    }
)
_PYTHON_BACKEND_MARKERS = (
    "fastapi",
    "flask",
    "django",
    "uvicorn",
    "gunicorn",
    "starlette",
    "aiohttp",
)
_PYTHON_ROOT_FILES = frozenset(
    {
        "requirements.txt",
        "pyproject.toml",
        "pipfile",
        "setup.py",
        "manage.py",
        "app.py",
        "main.py",
        "server.py",
        "wsgi.py",
        "asgi.py",
        "procfile",
    }
)
_NODE_SERVER_FILES = frozenset({"server.js", "server.mjs", "server.cjs", "app.js", "index.js"})

_VITE_CONFIG_RE = re.compile(r"^vite\.config\.(?:js|ts|mjs|cjs|mts|cts)$", re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BENIGN_ERROR_RE = re.compile(
    r"(?i)\b(?:0\s+errors?|0\s+failed|0\s+failures?|no\s+errors?|error-free)\b"
)
_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\berror\b|\berror:|failed|failure|exception|traceback|cannot find|"
    r"module not found|econnrefused|npm err!|syntaxerror|typeerror|referenceerror|"
    r"build failed|failed to compile|assertionerror|✕|×|\bnot ok\b)"
)
_WARNING_LINE_RE = re.compile(r"(?i)(?:\bwarn(?:ing)?\b|deprecated)")
_BENIGN_WARNING_RE = re.compile(r"(?i)\b(?:0\s+warnings?|no\s+warnings?)\b")
_COUNT_TOKEN_RE = re.compile(
    r"(\d+)\s+(failed|failing|passed|passing|skipped|pending|todo|total|errors?)",
    re.IGNORECASE,
)
_JEST_LINE_RE = re.compile(r"^\s*Tests:?\s+(.+)$", re.IGNORECASE)
_VITEST_PAREN_RE = re.compile(r"\((\d+)\)")
_TAP_LINE_RE = re.compile(
    r"^\s*#\s*(tests|pass|fail|skipped|todo)\s+(\d+)\s*$", re.IGNORECASE
)
_MOCHA_TOKEN_RE = re.compile(
    r"(\d+)\s+(passing|failing|pending)", re.IGNORECASE
)
_PYTEST_SUMMARY_RE = re.compile(r"\bin\s+[\d.]+s\b", re.IGNORECASE)
_HEALTH_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$")
_FASTAPI_APP_RE = re.compile(r"(?m)^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*FastAPI\s*\(")
_FLASK_APP_RE = re.compile(r"(?m)^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*Flask\s*\(")

_ALLOWED_NPM_SUBCOMMANDS = frozenset({"install", "run", "test", "start", "ci"})
_ALLOWED_INSTALL_FLAGS = frozenset(
    {
        "--no-audit",
        "--no-fund",
        "--ignore-scripts",
        "--no-progress",
        "--prefer-offline",
        "--offline",
        "--legacy-peer-deps",
    }
)
_FORBIDDEN_NPM_FLAGS = frozenset(
    {
        "-g",
        "--global",
        "--location=global",
        "--prefix",
        "--globalconfig",
        "--userconfig",
        "--registry",
        "--proxy",
        "--https-proxy",
        "--cafile",
    }
)
_FORBIDDEN_FLAG_PREFIXES = (
    "--location=global",
    "--global=",
    "--prefix=",
    "--globalconfig=",
    "--userconfig=",
    "--registry=",
    "--proxy=",
    "--https-proxy=",
    "--cafile=",
)
_FORBIDDEN_SUBCOMMANDS = frozenset(
    {
        "exec",
        "x",
        "publish",
        "unpublish",
        "link",
        "unlink",
        "adduser",
        "login",
        "logout",
        "config",
        "cache",
        "doctor",
        "audit",
        "update",
        "upgrade",
        "outdated",
        "owner",
        "access",
        "token",
        "team",
        "org",
        "hook",
        "init",
        "pack",
        "deprecate",
        "dist-tag",
        "star",
        "version",
        "view",
        "search",
        "whoami",
        "ls",
        "list",
        "root",
        "prefix",
        "bin",
        "help",
        "completion",
        "fund",
        "explain",
        "repo",
        "bugs",
        "docs",
        "home",
        "issues",
        "query",
        "rebuild",
        "dedupe",
        "prune",
        "shrinkwrap",
        "edit",
        "diff",
        "ping",
        "profile",
    }
)
_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9:_-]+$")


class CodingReactError(ValueError):
    """Base error for coding_react validation and planning failures."""


class CommandPlanError(CodingReactError):
    """An npm command plan could not be produced."""


class UnsafeCommandError(CommandPlanError):
    """A command or plan violates the project-local, no-shell policy."""


class PreviewPlanError(CodingReactError):
    """A local preview plan could not be produced."""


class HealthCheckError(CodingReactError):
    """A backend health check target or plan is invalid."""


@dataclass(frozen=True)
class _SourceView:
    path: Path | None
    inline: dict[str, str | bytes] | None
    metadata: dict[str, Any]
    is_workspace_version: bool
    project_dir: Path | None


@dataclass(frozen=True)
class _PackageInfo:
    present: bool
    valid: bool
    error: str | None
    name: str | None
    scripts: dict[str, str]
    dependencies: list[str]
    dev_dependencies: list[str]
    peer_dependencies: list[str]
    has_react: bool
    has_vite: bool
    has_next: bool
    has_backend_deps: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "valid": self.valid,
            "error": self.error,
            "name": self.name,
            "scripts": dict(self.scripts),
            "dependencies": list(self.dependencies),
            "dev_dependencies": list(self.dev_dependencies),
            "has_react": self.has_react,
            "has_vite": self.has_vite,
            "has_next": self.has_next,
            "has_backend_deps": self.has_backend_deps,
        }


def _deployment_block() -> dict[str, Any]:
    return {
        "public": False,
        "external": False,
        "performed": False,
        "requires_owner_approval": True,
        "note": (
            "Local planning/execution only. Public publishing, hosting or external "
            "deployment requires explicit owner approval and is not performed here."
        ),
    }


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(callable(is_junction) and is_junction())
    except OSError:
        return True


def _is_ignored_relative(relative: str) -> bool:
    parts = relative.split("/")
    return any(part.casefold() in _IGNORED_DIRS for part in parts[:-1])


def _looks_like_file_map(value: Mapping[str, Any]) -> bool:
    metadata_keys = {
        "owner_key",
        "project_id",
        "current_path",
        "current_version",
        "versions",
        "path",
        "project_dir",
        "root",
        "title",
        "files",
    }
    if any(key in value for key in metadata_keys):
        return False
    if not value:
        return False
    return all(
        isinstance(key, str) and isinstance(item, (str, bytes, bytearray))
        for key, item in value.items()
    )


def _normalize_inline_files(files: Mapping[str, Any]) -> dict[str, str | bytes]:
    result: dict[str, str | bytes] = {}
    for raw_key, value in files.items():
        if not isinstance(raw_key, str):
            raise CodingReactError("inline file paths must be strings")
        key = raw_key.replace("\\", "/")
        while key.startswith("./"):
            key = key[2:]
        if not key or key.startswith("/") or ":" in key:
            continue
        parts = key.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            continue
        if _is_ignored_relative(key):
            continue
        if isinstance(value, str):
            result[key] = value
        elif isinstance(value, (bytes, bytearray)):
            result[key] = bytes(value)
        else:
            raise CodingReactError(f"inline file content must be text or bytes: {key}")
    return result


def _read_project_json_quiet(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _read_current_sequence(path: Path, meta: Mapping[str, Any]) -> int | None:
    if path.exists() and not _is_link(path) and path.is_file():
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            raw = ""
        if raw.isdigit() and int(raw) >= 1:
            return int(raw)
    value = meta.get("current_version")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _resolve_view(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    require_version: bool = False,
) -> _SourceView:
    metadata: dict[str, Any] = {}
    path_value: Any = None
    inline: dict[str, str | bytes] | None = None
    is_version = False
    project_dir: Path | None = None

    if isinstance(project, Mapping):
        if "files" in project and isinstance(project["files"], Mapping):
            inline = _normalize_inline_files(project["files"])
            metadata = dict(project)
        elif _looks_like_file_map(project):
            inline = _normalize_inline_files(project)
            metadata = {}
        elif project.get("current_path"):
            path_value = project.get("current_path")
            metadata = dict(project)
            is_version = bool(
                project.get("current_version") is not None or "versions" in project
            )
            if project.get("path"):
                project_dir = Path(str(project["path"]))
        elif project.get("owner_key") and project.get("project_id"):
            effective_root = root if root is not None else project.get("root")
            try:
                loaded = load_project(
                    str(project["owner_key"]),
                    str(project["project_id"]),
                    root=effective_root,
                )
            except ProjectWorkspaceError as exc:
                raise CodingReactError(str(exc)) from exc
            metadata = loaded
            if loaded.get("path"):
                project_dir = Path(str(loaded["path"]))
            if loaded.get("current_path"):
                path_value = loaded["current_path"]
                is_version = True
            else:
                if require_version:
                    raise CodingReactError("project has no committed version")
                return _SourceView(None, {}, metadata, False, project_dir)
        elif project.get("path") or project.get("project_dir"):
            path_value = project.get("path") or project.get("project_dir")
            metadata = dict(project)
            if project.get("path") or project.get("project_dir"):
                project_dir = Path(str(path_value))
            is_version = project.get("current_version") is not None
        else:
            raise CodingReactError(
                "project must be workspace metadata, a directory path or a file map"
            )
    else:
        try:
            raw_path = os.fspath(project)
        except TypeError as exc:
            raise CodingReactError(
                "project must be workspace metadata, a directory path or a file map"
            ) from exc
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise CodingReactError("project path is invalid")
        path_value = raw_path

    if inline is not None:
        return _SourceView(None, inline, metadata, False, None)

    if path_value is None:
        raise CodingReactError("project path is missing")
    try:
        path = Path(path_value)
    except TypeError as exc:
        raise CodingReactError("project path is invalid") from exc
    if not path.is_absolute():
        path = Path.cwd() / path
    if _is_link(path):
        raise CodingReactError("project directory must not be a symlink")
    if not path.exists():
        raise CodingReactError("project path does not exist")
    if path.is_file():
        if path.name.casefold() == "package.json":
            path = path.parent
        else:
            raise CodingReactError("project path must be a directory")
    if not path.is_dir():
        raise CodingReactError("project path must be a directory")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CodingReactError("project path cannot be resolved") from exc

    project_json = resolved / "project.json"
    if not is_version and project_json.is_file() and not _is_link(project_json):
        raw_meta = _read_project_json_quiet(project_json)
        if raw_meta is not None:
            if not metadata:
                metadata = raw_meta
            project_dir = project_dir or resolved
            current_seq = _read_current_sequence(resolved / "current", raw_meta)
            metadata["current_version"] = current_seq
            metadata["path"] = str(resolved)
            metadata["project_dir"] = str(resolved)
            if current_seq is not None:
                version_path = resolved / "versions" / str(current_seq)
                if _is_link(version_path) or not version_path.is_dir():
                    raise CodingReactError("current committed version is unavailable")
                try:
                    resolved = version_path.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise CodingReactError(
                        "current committed version cannot be resolved"
                    ) from exc
                metadata["current_path"] = str(resolved)
                is_version = True
            else:
                if require_version:
                    raise CodingReactError("project has no committed version")
                return _SourceView(None, {}, metadata, False, project_dir)

    if is_version and project_dir is None and resolved.parent.name == "versions":
        project_dir = resolved.parent.parent

    return _SourceView(resolved, None, metadata, is_version, project_dir)


def _list_files(view: _SourceView) -> list[str]:
    if view.inline is not None:
        return sorted(rel for rel in view.inline if not _is_ignored_relative(rel))
    root = view.path
    if root is None or _is_link(root) or not root.is_dir():
        return []
    entries: list[str] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        dirnames.sort()
        filenames.sort()
        for dirname in list(dirnames):
            if (
                dirname.casefold() in _IGNORED_DIRS
                or _is_link(current_path / dirname)
            ):
                dirnames.remove(dirname)
        for filename in filenames:
            file_path = current_path / filename
            if _is_link(file_path) or not file_path.is_file():
                continue
            try:
                relative = file_path.relative_to(root).as_posix()
            except ValueError:
                continue
            entries.append(relative)
            if len(entries) >= MAX_SCAN_FILES:
                return sorted(entries)
    return sorted(entries)


def _read_text(view: _SourceView, relative: str) -> str | None:
    if view.inline is not None:
        value = view.inline.get(relative)
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return value.decode("utf-8", errors="replace")
    if view.path is None:
        return None
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    target = view.path.joinpath(*parts)
    try:
        if _is_link(target) or not target.is_file():
            return None
        resolved = target.resolve(strict=True)
        if resolved != view.path and not resolved.is_relative_to(view.path):
            return None
        if resolved.stat().st_size > MAX_TEXT_FILE_BYTES:
            return None
        return resolved.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError):
        return None


def _dep_names(value: Any) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    return sorted(
        {
            str(key).casefold()
            for key in value
            if isinstance(key, str) and key.strip()
        }
    )


def _load_package_info(view: _SourceView, files: list[str]) -> _PackageInfo:
    root_files = {rel.casefold(): rel for rel in files if "/" not in rel}
    package_rel = root_files.get("package.json")
    if package_rel is None:
        return _PackageInfo(
            present=False,
            valid=False,
            error=None,
            name=None,
            scripts={},
            dependencies=[],
            dev_dependencies=[],
            peer_dependencies=[],
            has_react=False,
            has_vite=False,
            has_next=False,
            has_backend_deps=False,
        )
    text = _read_text(view, package_rel)
    if text is None:
        return _PackageInfo(
            present=True,
            valid=False,
            error="package.json is unreadable",
            name=None,
            scripts={},
            dependencies=[],
            dev_dependencies=[],
            peer_dependencies=[],
            has_react=False,
            has_vite=False,
            has_next=False,
            has_backend_deps=False,
        )
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        return _PackageInfo(
            present=True,
            valid=False,
            error=f"package.json is invalid JSON: {exc.msg}",
            name=None,
            scripts={},
            dependencies=[],
            dev_dependencies=[],
            peer_dependencies=[],
            has_react=False,
            has_vite=False,
            has_next=False,
            has_backend_deps=False,
        )
    if not isinstance(data, dict):
        return _PackageInfo(
            present=True,
            valid=False,
            error="package.json must contain a JSON object",
            name=None,
            scripts={},
            dependencies=[],
            dev_dependencies=[],
            peer_dependencies=[],
            has_react=False,
            has_vite=False,
            has_next=False,
            has_backend_deps=False,
        )
    raw_scripts = data.get("scripts")
    scripts: dict[str, str] = {}
    if isinstance(raw_scripts, Mapping):
        for key, value in raw_scripts.items():
            if isinstance(key, str) and isinstance(value, str):
                scripts[key] = value
    dependencies = _dep_names(data.get("dependencies"))
    dev_dependencies = _dep_names(data.get("devDependencies"))
    peer_dependencies = _dep_names(data.get("peerDependencies"))
    all_deps = set(dependencies) | set(dev_dependencies) | set(peer_dependencies)
    name_value = data.get("name")
    return _PackageInfo(
        present=True,
        valid=True,
        error=None,
        name=name_value if isinstance(name_value, str) else None,
        scripts=scripts,
        dependencies=dependencies,
        dev_dependencies=dev_dependencies,
        peer_dependencies=peer_dependencies,
        has_react=bool(all_deps & {"react", "react-dom"}),
        has_vite="vite" in all_deps,
        has_next="next" in all_deps,
        has_backend_deps=bool(all_deps & _NODE_BACKEND_DEPS),
    )


def _find_script(scripts: Mapping[str, str], name: str) -> tuple[str | None, str | None]:
    for key, value in scripts.items():
        if key.casefold() == name.casefold():
            return key, value
    return None, None


def _is_default_test_script(script: str) -> bool:
    lowered = " ".join(script.casefold().split())
    return "no test specified" in lowered and (
        "exit 1" in lowered or "error" in lowered
    )


def _react_markers(
    files: list[str], package: _PackageInfo
) -> tuple[list[str], list[str]]:
    evidence: list[str] = []
    frameworks: set[str] = set()
    all_deps = (
        set(package.dependencies)
        | set(package.dev_dependencies)
        | set(package.peer_dependencies)
    )
    for dep in sorted(all_deps & _REACT_DEPS):
        evidence.append(f"dependency: {dep}")
        frameworks.add(dep)
    vite_configs = sorted(
        rel for rel in files if _VITE_CONFIG_RE.match(rel.rsplit("/", 1)[-1])
    )
    if package.has_vite:
        evidence.append("dependency: vite")
        frameworks.add("vite")
    for rel in vite_configs[:3]:
        evidence.append(f"file: {rel}")
        frameworks.add("vite")
    jsx_files = [
        rel for rel in files if Path(rel).suffix.casefold() in {".jsx", ".tsx"}
    ]
    if not jsx_files:
        jsx_files = [
            rel
            for rel in files
            if rel.casefold().startswith("src/")
            and Path(rel).stem.casefold() in {"app", "main", "index"}
            and Path(rel).suffix.casefold() in {".js", ".ts"}
        ]
    for rel in jsx_files[:3]:
        evidence.append(f"file: {rel}")
    for script_name, script_value in sorted(package.scripts.items()):
        lowered = script_value.casefold()
        for tool in ("vite", "react-scripts", "next"):
            if tool in lowered:
                evidence.append(f"script: {script_name} uses {tool}")
                frameworks.add(tool)
                break
    if package.has_next:
        frameworks.add("next")
    return list(dict.fromkeys(evidence)), sorted(frameworks)


def _backend_markers(
    view: _SourceView,
    files: list[str],
    package: _PackageInfo,
) -> tuple[list[str], list[str]]:
    evidence: list[str] = []
    frameworks: set[str] = set()
    root_files = {rel.casefold(): rel for rel in files if "/" not in rel}
    all_deps = (
        set(package.dependencies)
        | set(package.dev_dependencies)
        | set(package.peer_dependencies)
    )

    for dep in sorted(all_deps & _NODE_BACKEND_DEPS):
        evidence.append(f"dependency: {dep}")
        frameworks.add(dep)

    for script_name, script_value in sorted(package.scripts.items()):
        if script_name.casefold() not in {"start", "dev", "serve"}:
            continue
        lowered = script_value.casefold()
        if any(
            token in lowered
            for token in (
                "node ",
                "nodemon",
                "ts-node",
                "server.js",
                "server.mjs",
                "server.cjs",
                "app.js",
                "uvicorn",
                "gunicorn",
                "flask",
                "manage.py",
            )
        ):
            evidence.append(f"script: {script_name} runs {script_value.strip()[:80]}")

    for name in sorted(_PYTHON_ROOT_FILES):
        rel = root_files.get(name)
        if rel is None:
            continue
        text = _read_text(view, rel) or ""
        lowered = text.casefold()
        if name == "manage.py":
            evidence.append(f"file: {rel} (Django manage.py)")
            frameworks.add("django")
            continue
        if name in {"requirements.txt", "pyproject.toml", "pipfile", "setup.py"}:
            for marker in _PYTHON_BACKEND_MARKERS:
                if marker in lowered:
                    evidence.append(f"file: {rel} mentions {marker}")
                    frameworks.add(marker)
            continue
        if name == "procfile":
            if "web:" in lowered:
                evidence.append(f"file: {rel} declares a web process")
            continue
        if name in {"wsgi.py", "asgi.py"}:
            evidence.append(f"file: {rel} (WSGI/ASGI entry)")
        for marker in _PYTHON_BACKEND_MARKERS:
            if marker in lowered:
                evidence.append(f"file: {rel} mentions {marker}")
                frameworks.add(marker)
        if name in {"app.py", "main.py", "server.py"} and re.search(
            r"if\s+__name__\s*==\s*['\"]__main__['\"]", text
        ):
            evidence.append(f"file: {rel} has a __main__ entry point")

    for rel in files:
        if "/" in rel:
            continue
        lowered_name = rel.casefold()
        if lowered_name not in _NODE_SERVER_FILES:
            continue
        text = _read_text(view, rel) or ""
        if re.search(
            r"(?:express\s*\(|fastify\s*\(|createServer\s*\(|\.listen\s*\()",
            text,
        ):
            evidence.append(f"file: {rel} looks like a Node server")
            frameworks.add("node")

    return list(dict.fromkeys(evidence)), sorted(frameworks)


def _detect_view(view: _SourceView) -> dict[str, Any]:
    files = _list_files(view)
    root_files = {rel.casefold(): rel for rel in files if "/" not in rel}
    package = _load_package_info(view, files)
    react_evidence, react_frameworks = _react_markers(files, package)
    backend_evidence, backend_frameworks = _backend_markers(view, files, package)

    static_evidence: list[str] = []
    index_rel = root_files.get("index.html")
    if index_rel is not None:
        static_evidence.append(f"file: {index_rel}")
    if not static_evidence and any(
        Path(rel).suffix.casefold() in {".css", ".js", ".html"} for rel in files
    ):
        static_evidence.append("static assets without framework markers")

    if react_evidence:
        project_type = "react"
        reasons = react_evidence
        frameworks = react_frameworks
    elif backend_evidence:
        project_type = "backend"
        reasons = backend_evidence
        frameworks = backend_frameworks
    else:
        project_type = "static"
        reasons = static_evidence or [
            "no react or backend markers detected; defaulting to static"
        ]
        frameworks = []

    vite_configs = sorted(
        rel for rel in files if _VITE_CONFIG_RE.match(rel.rsplit("/", 1)[-1])
    )
    metadata = view.metadata
    project_id = metadata.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        project_id = view.path.name if view.path is not None else "inline"
    version = metadata.get("current_version")
    if not isinstance(version, int) or isinstance(version, bool):
        version = None

    return {
        "schema": DETECTION_SCHEMA,
        "project_type": project_type,
        "reasons": list(dict.fromkeys(reasons)),
        "evidence": {
            "react": list(dict.fromkeys(react_evidence)),
            "backend": list(dict.fromkeys(backend_evidence)),
            "static": list(dict.fromkeys(static_evidence)),
        },
        "frameworks": frameworks,
        "package_manager": "npm" if package.present else None,
        "has_package_json": package.present,
        "package_json": package.as_dict(),
        "has_index_html": "index.html" in root_files,
        "vite_config_files": vite_configs,
        "file_count": len(files),
        "files": files[:MAX_DETECTION_FILES],
        "source": str(view.path) if view.path is not None else "inline",
        "is_workspace_version": view.is_workspace_version,
        "project_id": project_id,
        "version": version,
        "metadata": {
            "owner_key": metadata.get("owner_key"),
            "title": metadata.get("title"),
        },
    }


def detect_project_type(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Classify a project as ``static``, ``react`` or ``backend``.

    ``project`` may be workspace metadata (``load_project``/``create_project``
    result), a directory path, or an inline ``{relative_path: content}`` map.
    The detector reads at most a bounded set of files, ignores dependency/build
    directories, never follows symlinks and never executes anything.
    """

    view = _resolve_view(project, root=root, require_version=False)
    return _detect_view(view)


def _validate_timeout(value: Any, label: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CommandPlanError(f"{label} must be a number of seconds")
    if not (MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS):
        raise CommandPlanError(
            f"{label} must be between {MIN_TIMEOUT_SECONDS} and "
            f"{MAX_TIMEOUT_SECONDS} seconds"
        )
    numeric = float(value)
    return int(numeric) if numeric.is_integer() else numeric


def project_local_env(project_root: str | os.PathLike[str]) -> dict[str, str]:
    """Return npm environment overrides scoped to the project directory."""

    root = Path(project_root)
    try:
        root = root.resolve(strict=False)
    except (OSError, RuntimeError):
        pass
    cache_dir = root / ".sahayak" / "npm-cache"
    userconfig = root / ".sahayak" / "npmrc"
    return {
        "CI": "true",
        "NO_COLOR": "1",
        "NPM_CONFIG_AUDIT": "false",
        "NPM_CONFIG_FUND": "false",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_GLOBAL": "false",
        "NPM_CONFIG_CACHE": str(cache_dir),
        "NPM_CONFIG_USERCONFIG": str(userconfig),
    }


def build_runner_env(
    project_root: str | os.PathLike[str],
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a sanitised subprocess environment for project-local npm runs.

    Removes ``NODE_PATH``/``NODE_OPTIONS`` (global module resolution and code
    injection), inherited ``NPM_CONFIG_*`` settings, and credential-shaped
    variables before applying :func:`project_local_env` overrides.
    """

    source_env = os.environ if base_env is None else base_env
    sanitized: dict[str, str] = {}
    for key, value in source_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        upper = key.upper()
        if upper in {"NODE_PATH", "NODE_OPTIONS"}:
            continue
        if upper.startswith("NPM_CONFIG_"):
            continue
        if any(
            token in upper
            for token in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
        ):
            continue
        if upper.endswith("_AUTH") or upper.endswith("_AUTH_TOKEN"):
            continue
        sanitized[key] = value
    sanitized.update(project_local_env(project_root))
    return sanitized


def assert_safe_npm_argv(argv: Sequence[str]) -> list[str]:
    """Validate an npm argv against the project-local, no-shell policy.

    Only ``npm install`` (no package arguments, safe flags only),
    ``npm run <script>``, ``npm test``, ``npm start`` and ``npm ci`` are
    accepted.  Global flags, registry/prefix overrides, ``npx``, ``npm exec``,
    publish/config commands and shell metacharacters are rejected.
    """

    if isinstance(argv, (str, bytes, bytearray)) or not isinstance(argv, Sequence):
        raise UnsafeCommandError("npm command must be an argv sequence, not a string")
    items = list(argv)
    if not items:
        raise UnsafeCommandError("npm command is empty")
    for item in items:
        if not isinstance(item, str) or not item:
            raise UnsafeCommandError("npm argv entries must be non-empty strings")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise UnsafeCommandError("npm argv must not contain control characters")
    if items[0] != "npm":
        raise UnsafeCommandError("only npm commands are allowed")
    if len(items) < 2:
        raise UnsafeCommandError("npm command is missing a subcommand")
    subcommand = items[1]
    if subcommand in _FORBIDDEN_SUBCOMMANDS:
        raise UnsafeCommandError(f"npm subcommand is not allowed: {subcommand}")
    if subcommand not in _ALLOWED_NPM_SUBCOMMANDS:
        raise UnsafeCommandError(f"npm subcommand is not allowed: {subcommand}")

    args = items[2:]
    after_separator = False
    for index, arg in enumerate(args):
        if arg == "--":
            after_separator = True
            continue
        if not after_separator:
            if arg in _FORBIDDEN_NPM_FLAGS or arg.startswith(_FORBIDDEN_FLAG_PREFIXES):
                raise UnsafeCommandError(f"global or registry npm flag rejected: {arg}")
            if arg.startswith("--registry") or arg.startswith("--prefix"):
                raise UnsafeCommandError(f"npm flag rejected: {arg}")
        if subcommand == "install" and not after_separator:
            if not arg.startswith("-"):
                raise UnsafeCommandError(
                    "npm install must use package.json only; package arguments are rejected"
                )
            if arg not in _ALLOWED_INSTALL_FLAGS:
                raise UnsafeCommandError(f"npm install flag rejected: {arg}")
        if subcommand == "ci" and not after_separator and not arg.startswith("-"):
            raise UnsafeCommandError("npm ci does not accept package arguments")
        if subcommand == "run" and index == 0 and not after_separator:
            if not _SCRIPT_NAME_RE.fullmatch(arg):
                raise UnsafeCommandError(f"npm script name is invalid: {arg}")
        if subcommand in {"run", "test", "start"} and after_separator:
            # Arguments after ``--`` are passed to the project script, not npm;
            # control characters were already rejected above.
            continue
        if subcommand in {"test", "start"} and not after_separator and not arg.startswith("-"):
            raise UnsafeCommandError(f"unexpected npm argument: {arg}")

    if subcommand == "run":
        if not args or args[0] == "--" or args[0].startswith("-"):
            raise UnsafeCommandError("npm run requires a script name")
    return items


def validate_npm_command(argv: Sequence[str]) -> list[str]:
    """Validate an npm argv and return it as a list."""

    return assert_safe_npm_argv(argv)


def _validate_command_entry(command: Mapping[str, Any]) -> None:
    argv = command.get("argv")
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes, bytearray)):
        raise UnsafeCommandError("command argv must be a sequence")
    assert_safe_npm_argv(argv)
    if command.get("shell") is not False:
        raise UnsafeCommandError("command must declare shell=False")
    timeout = command.get("timeout_seconds")
    _validate_timeout(timeout, "command timeout_seconds")
    cwd = command.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        raise UnsafeCommandError("command cwd is required")


def assert_safe_command_plan(plan: Mapping[str, Any]) -> None:
    """Validate a command plan's shell, argv, timeout and cwd invariants."""

    if not isinstance(plan, Mapping):
        raise UnsafeCommandError("command plan must be a mapping")
    if plan.get("shell") is not False:
        raise UnsafeCommandError("command plan must declare shell=False")
    if plan.get("public_deployment") is True:
        raise UnsafeCommandError("public deployment is not allowed in a command plan")
    commands = plan.get("commands", [])
    if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes, bytearray)):
        raise UnsafeCommandError("plan commands must be a sequence")
    for command in commands:
        if not isinstance(command, Mapping):
            raise UnsafeCommandError("plan command must be a mapping")
        _validate_command_entry(command)


def _command_entry(
    *,
    name: str,
    argv: Sequence[str],
    cwd: Path,
    timeout_seconds: int | float,
    network_required: bool,
    description: str,
    env_overrides: Mapping[str, str],
) -> dict[str, Any]:
    validated = assert_safe_npm_argv(argv)
    return {
        "name": name,
        "argv": validated,
        "shell": False,
        "cwd": str(cwd),
        "timeout_seconds": timeout_seconds,
        "network_required": network_required,
        "project_local_only": True,
        "env_overrides": dict(env_overrides),
        "description": description,
    }


def _resolve_workdir(workdir: str | os.PathLike[str], source: Path) -> Path:
    try:
        path = Path(workdir)
    except TypeError as exc:
        raise UnsafeCommandError("workdir is invalid") from exc
    if not path.is_absolute():
        path = Path.cwd() / path
    if _is_link(path):
        raise UnsafeCommandError("workdir must not be a symlink")
    if not path.exists() or not path.is_dir():
        raise UnsafeCommandError("workdir must be an existing directory")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise UnsafeCommandError("workdir cannot be resolved") from exc
    source_resolved = source.resolve(strict=True)
    if resolved == source_resolved or resolved.is_relative_to(source_resolved):
        raise UnsafeCommandError(
            "workdir must be a separate working copy, not the immutable version directory"
        )
    return resolved


def build_npm_command_plan(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    workdir: str | os.PathLike[str] | None = None,
    timeout_seconds: int | float = DEFAULT_TIMEOUT_SECONDS,
    install_timeout_seconds: int | float | None = None,
    build_timeout_seconds: int | float | None = None,
    test_timeout_seconds: int | float | None = None,
    allow_install: bool = True,
    allow_install_scripts: bool = False,
) -> dict[str, Any]:
    """Build a bounded, project-local npm command plan.

    The plan is descriptive: nothing is executed.  Commands are derived from
    the project's ``package.json`` scripts, always use ``shell=False``, have
    bounded timeouts and only target the project working directory.  No
    package arguments, global installs, ``npx`` downloads or registry overrides
    are ever planned.
    """

    view = _resolve_view(project, root=root, require_version=True)
    if view.path is None:
        raise CommandPlanError("npm command plan requires a project directory")
    detection = _detect_view(view)
    source = view.path
    cwd = source
    working_copy_required = False
    if view.is_workspace_version:
        if workdir is not None:
            cwd = _resolve_workdir(workdir, source)
        else:
            working_copy_required = True
    elif workdir is not None:
        cwd = _resolve_workdir(workdir, source)

    default_timeout = _validate_timeout(timeout_seconds, "timeout_seconds")
    install_timeout = (
        _validate_timeout(install_timeout_seconds, "install_timeout_seconds")
        if install_timeout_seconds is not None
        else default_timeout
    )
    build_timeout = (
        _validate_timeout(build_timeout_seconds, "build_timeout_seconds")
        if build_timeout_seconds is not None
        else default_timeout
    )
    test_timeout = (
        _validate_timeout(test_timeout_seconds, "test_timeout_seconds")
        if test_timeout_seconds is not None
        else default_timeout
    )

    env_overrides = project_local_env(cwd)
    package = detection["package_json"]
    scripts: dict[str, str] = dict(package.get("scripts") or {})
    commands: list[dict[str, Any]] = []
    omitted: list[dict[str, str]] = []
    available = bool(package.get("present") and package.get("valid"))
    reason: str | None = None

    if not package.get("present"):
        reason = "no package.json in project"
    elif not package.get("valid"):
        reason = str(package.get("error") or "package.json is invalid")

    if available:
        if allow_install:
            install_argv = ["npm", "install", "--no-audit", "--no-fund"]
            if not allow_install_scripts:
                install_argv.append("--ignore-scripts")
            commands.append(
                _command_entry(
                    name="install",
                    argv=install_argv,
                    cwd=cwd,
                    timeout_seconds=install_timeout,
                    network_required=True,
                    description=(
                        "Install dependencies from package.json/package-lock.json into "
                        "project-local node_modules"
                    ),
                    env_overrides=env_overrides,
                )
            )
        else:
            omitted.append({"name": "install", "reason": "install disabled by policy"})

        build_key, build_script = _find_script(scripts, "build")
        if build_key is not None and build_script and build_script.strip():
            commands.append(
                _command_entry(
                    name="build",
                    argv=["npm", "run", build_key],
                    cwd=cwd,
                    timeout_seconds=build_timeout,
                    network_required=False,
                    description="Run the project's build script",
                    env_overrides=env_overrides,
                )
            )
        else:
            omitted.append(
                {"name": "build", "reason": "no build script in package.json"}
            )

        test_key, test_script = _find_script(scripts, "test")
        if test_key is not None and test_script and test_script.strip():
            if _is_default_test_script(test_script):
                omitted.append(
                    {
                        "name": "test",
                        "reason": "default npm test placeholder is not a real test suite",
                    }
                )
            else:
                commands.append(
                    _command_entry(
                        name="test",
                        argv=["npm", "test"],
                        cwd=cwd,
                        timeout_seconds=test_timeout,
                        network_required=False,
                        description="Run the project's test script non-interactively (CI=true)",
                        env_overrides=env_overrides,
                    )
                )
        else:
            omitted.append({"name": "test", "reason": "no test script in package.json"})

    plan: dict[str, Any] = {
        "schema": COMMAND_PLAN_SCHEMA,
        "project_type": detection["project_type"],
        "project_id": detection.get("project_id"),
        "version": detection.get("version"),
        "root": str(cwd),
        "source_path": str(source),
        "cwd": str(cwd),
        "immutable_source": view.is_workspace_version,
        "working_copy_required": working_copy_required,
        "available": available,
        "reason": reason,
        "package_manager": "npm",
        "commands": commands,
        "omitted": omitted,
        "stop_on_failure": True,
        "shell": False,
        "no_shell": True,
        "timeout_bounds": {
            "min_seconds": MIN_TIMEOUT_SECONDS,
            "max_seconds": MAX_TIMEOUT_SECONDS,
            "default_seconds": DEFAULT_TIMEOUT_SECONDS,
        },
        "env_overrides": dict(env_overrides),
        "dependency_policy": {
            "scope": "project-local",
            "project_local_only": True,
            "global_installs_allowed": False,
            "npx_remote_allowed": False,
            "shell_allowed": False,
            "package_args_allowed": False,
            "install_scripts_allowed": bool(allow_install_scripts),
            "install_target": str(cwd / "node_modules"),
            "cache_dir": env_overrides["NPM_CONFIG_CACHE"],
            "node_path_removed": True,
            "network": {
                "install_requires_registry": True,
                "build_expected_network": False,
                "test_expected_network": False,
            },
            "note": (
                "Only project-local npm commands derived from package.json; no global "
                "installs, npx downloads, shell=True or public deployment."
            ),
        },
        "local_only": True,
        "public_deployment": False,
        "approval_required_for_public_deployment": True,
        "deployment": _deployment_block(),
    }
    assert_safe_command_plan(plan)
    return plan


def _clean_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = _ANSI_RE.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... (truncated)"


def _extract_lines(text: str, pattern: re.Pattern[str], *, benign: re.Pattern[str] | None, limit: int) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or len(line) > 600:
            continue
        if benign is not None and benign.search(line):
            continue
        if not pattern.search(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        found.append(line)
        if len(found) >= limit:
            break
    return found


def _extract_errors(
    stdout: str,
    stderr: str,
    *,
    returncode: int | None,
    timed_out: bool,
    error: str | None,
) -> list[str]:
    combined = "\n".join(part for part in (stderr, stdout) if part)
    errors = _extract_lines(
        combined,
        _ERROR_LINE_RE,
        benign=_BENIGN_ERROR_RE,
        limit=MAX_ERROR_LINES,
    )
    extras: list[str] = []
    if error:
        extras.append(str(error))
    if timed_out:
        extras.append("process timed out")
    elif returncode not in (None, 0) and not errors:
        extras.append(f"process exited with code {returncode}")
    for extra in extras:
        if extra not in errors:
            errors.insert(0, extra)
    return errors[:MAX_ERROR_LINES]


def _extract_warnings(stdout: str, stderr: str) -> list[str]:
    combined = "\n".join(part for part in (stderr, stdout) if part)
    return _extract_lines(
        combined,
        _WARNING_LINE_RE,
        benign=_BENIGN_WARNING_RE,
        limit=MAX_WARNING_LINES,
    )


def _counts_from_tokens(text: str) -> dict[str, int | None]:
    counts: dict[str, int | None] = {
        "passed": None,
        "failed": None,
        "skipped": None,
        "total": None,
    }
    for match in _COUNT_TOKEN_RE.finditer(text):
        number = int(match.group(1))
        word = match.group(2).casefold()
        if word in {"failed", "failing", "error", "errors"}:
            key = "failed"
        elif word in {"passed", "passing"}:
            key = "passed"
        elif word in {"skipped", "pending", "todo"}:
            key = "skipped"
        else:
            key = "total"
        if key == "skipped" and counts[key] is not None:
            counts[key] = (counts[key] or 0) + number
        else:
            counts[key] = number
    return counts


def _has_counts(counts: Mapping[str, int | None]) -> bool:
    return any(value is not None for value in counts.values())


def _parse_test_counts(text: str) -> dict[str, int | None]:
    lines = text.splitlines()
    for line in lines:
        match = _JEST_LINE_RE.match(line)
        if not match:
            continue
        counts = _counts_from_tokens(match.group(1))
        if not _has_counts(counts):
            continue
        if counts["passed"] is not None and counts["failed"] is None:
            counts["failed"] = 0
        if counts["total"] is None:
            paren = _VITEST_PAREN_RE.search(match.group(1))
            if paren:
                counts["total"] = int(paren.group(1))
        return counts

    tap_counts: dict[str, int | None] = {
        "passed": None,
        "failed": None,
        "skipped": None,
        "total": None,
    }
    tap_found = False
    for line in lines:
        match = _TAP_LINE_RE.match(line)
        if not match:
            continue
        tap_found = True
        label = match.group(1).casefold()
        value = int(match.group(2))
        if label == "tests":
            tap_counts["total"] = value
        elif label == "pass":
            tap_counts["passed"] = value
        elif label == "fail":
            tap_counts["failed"] = value
        elif label in {"skipped", "todo"}:
            current = tap_counts["skipped"] or 0
            tap_counts["skipped"] = current + value
    if tap_found and _has_counts(tap_counts):
        if tap_counts["total"] is None:
            known = [
                tap_counts[key] or 0
                for key in ("passed", "failed", "skipped")
                if tap_counts[key] is not None
            ]
            if known:
                tap_counts["total"] = sum(known)
        return tap_counts

    mocha_counts: dict[str, int | None] = {
        "passed": None,
        "failed": None,
        "skipped": None,
        "total": None,
    }
    mocha_found = False
    for line in lines:
        for match in _MOCHA_TOKEN_RE.finditer(line):
            mocha_found = True
            value = int(match.group(1))
            word = match.group(2).casefold()
            if word == "passing":
                mocha_counts["passed"] = value
            elif word == "failing":
                mocha_counts["failed"] = value
            elif word == "pending":
                mocha_counts["skipped"] = value
    if mocha_found and _has_counts(mocha_counts):
        known = [
            mocha_counts[key] or 0
            for key in ("passed", "failed", "skipped")
            if mocha_counts[key] is not None
        ]
        if known:
            mocha_counts["total"] = sum(known)
        return mocha_counts

    for line in lines:
        if not _PYTEST_SUMMARY_RE.search(line):
            continue
        if not any(
            token in line.casefold()
            for token in ("passed", "failed", "skipped", "error")
        ):
            continue
        counts = _counts_from_tokens(line)
        if _has_counts(counts):
            if counts["total"] is None:
                known = [
                    counts[key] or 0
                    for key in ("passed", "failed", "skipped")
                    if counts[key] is not None
                ]
                if known:
                    counts["total"] = sum(known)
            return counts

    return {"passed": None, "failed": None, "skipped": None, "total": None}


def _format_counts(
    passed: int | None,
    failed: int | None,
    skipped: int | None,
    total: int | None,
) -> str:
    parts: list[str] = []
    if passed is not None:
        parts.append(f"{passed} passed")
    if failed is not None:
        parts.append(f"{failed} failed")
    if skipped is not None:
        parts.append(f"{skipped} skipped")
    if total is not None:
        parts.append(f"{total} total")
    return ", ".join(parts)


def parse_build_result(
    stdout: str | bytes | None = "",
    stderr: str | bytes | None = "",
    *,
    returncode: int | None = 0,
    timed_out: bool = False,
    duration_seconds: float | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Parse a build command result honestly from exit code and output.

    A non-zero exit code or timeout is always ``ok: False`` regardless of log
    text; a zero exit code is ``ok: True`` while still reporting extracted
    error/warning lines.
    """

    stdout_text = _clean_output(stdout)
    stderr_text = _clean_output(stderr)
    errors = _extract_errors(
        stdout_text,
        stderr_text,
        returncode=returncode,
        timed_out=timed_out,
        error=error,
    )
    warnings = _extract_warnings(stdout_text, stderr_text)
    exit_code_ok = returncode == 0 and not timed_out
    ok = bool(exit_code_ok)
    if timed_out:
        summary = "build timed out"
    elif ok:
        summary = "build passed (exit 0)"
    else:
        code = f"exit {returncode}" if returncode is not None else "no exit code"
        detail = errors[0] if errors else "unknown error"
        summary = f"build failed ({code}): {detail}"
    result: dict[str, Any] = {
        "ok": ok,
        "exit_code_ok": exit_code_ok,
        "returncode": returncode,
        "timed_out": bool(timed_out),
        "errors": errors,
        "warnings": warnings,
        "summary": summary,
    }
    if duration_seconds is not None:
        result["duration_seconds"] = duration_seconds
    return result


def parse_test_result(
    stdout: str | bytes | None = "",
    stderr: str | bytes | None = "",
    *,
    returncode: int | None = 0,
    timed_out: bool = False,
    duration_seconds: float | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Parse a test command result, including framework counts, honestly.

    ``ok`` requires a zero exit code, no timeout and no reported failed tests.
    Counts are only reported when present in the output; missing counts remain
    ``None`` rather than being invented.
    """

    stdout_text = _clean_output(stdout)
    stderr_text = _clean_output(stderr)
    combined = "\n".join(part for part in (stdout_text, stderr_text) if part)
    counts = _parse_test_counts(combined)
    passed = counts["passed"]
    failed = counts["failed"]
    skipped = counts["skipped"]
    total = counts["total"]
    if total is None and any(value is not None for value in (passed, failed, skipped)):
        total = (passed or 0) + (failed or 0) + (skipped or 0)

    exit_code_ok = returncode == 0 and not timed_out
    reported_failures = failed is not None and failed > 0
    ok = bool(exit_code_ok and not reported_failures)

    errors = _extract_errors(
        stdout_text,
        stderr_text,
        returncode=returncode,
        timed_out=timed_out,
        error=error,
    )
    if timed_out and not any("timed out" in item.casefold() for item in errors):
        errors.insert(0, "test run timed out")
    elif reported_failures and exit_code_ok and not errors:
        errors.insert(0, f"{failed} test(s) failed despite exit code 0")
    warnings = _extract_warnings(stdout_text, stderr_text)
    counts_text = _format_counts(passed, failed, skipped, total)
    if timed_out:
        summary = "tests timed out" + (f" ({counts_text})" if counts_text else "")
    elif ok:
        summary = "tests passed (exit 0" + (f", {counts_text}" if counts_text else "") + ")"
    else:
        code = f"exit {returncode}" if returncode is not None else "no exit code"
        summary = (
            "tests failed ("
            + code
            + (f", {counts_text}" if counts_text else "")
            + ")"
        )
    result: dict[str, Any] = {
        "ok": ok,
        "exit_code_ok": exit_code_ok,
        "returncode": returncode,
        "timed_out": bool(timed_out),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "total": total,
        "errors": errors,
        "warnings": warnings,
        "summary": summary,
    }
    if duration_seconds is not None:
        result["duration_seconds"] = duration_seconds
    return result


def _parse_install_result(
    stdout: str,
    stderr: str,
    *,
    returncode: int | None,
    timed_out: bool,
    duration_seconds: float | None,
    error: str | None,
) -> dict[str, Any]:
    errors = _extract_errors(
        stdout,
        stderr,
        returncode=returncode,
        timed_out=timed_out,
        error=error,
    )
    warnings = _extract_warnings(stdout, stderr)
    ok = returncode == 0 and not timed_out
    if timed_out:
        summary = "install timed out"
    elif ok:
        summary = "install passed (exit 0)"
    else:
        code = f"exit {returncode}" if returncode is not None else "no exit code"
        detail = errors[0] if errors else "unknown error"
        summary = f"install failed ({code}): {detail}"
    result: dict[str, Any] = {
        "ok": ok,
        "exit_code_ok": returncode == 0 and not timed_out,
        "returncode": returncode,
        "timed_out": bool(timed_out),
        "errors": errors,
        "warnings": warnings,
        "summary": summary,
    }
    if duration_seconds is not None:
        result["duration_seconds"] = duration_seconds
    return result


def _default_runner(
    argv: Sequence[str],
    *,
    cwd: str,
    timeout: float,
    env: Mapping[str, str],
) -> Any:
    return subprocess.run(
        list(argv),
        cwd=cwd,
        timeout=timeout,
        env=dict(env),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _normalize_runner_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        returncode = raw.get("returncode")
        stdout = raw.get("stdout", "")
        stderr = raw.get("stderr", "")
        timed_out = bool(raw.get("timed_out", False))
        error = raw.get("error")
    else:
        returncode = getattr(raw, "returncode", None)
        stdout = getattr(raw, "stdout", "")
        stderr = getattr(raw, "stderr", "")
        timed_out = bool(getattr(raw, "timed_out", False))
        error = getattr(raw, "error", None)
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        returncode = None
    return {
        "returncode": returncode,
        "stdout": _clean_output(stdout),
        "stderr": _clean_output(stderr),
        "timed_out": timed_out,
        "error": str(error) if error else None,
    }


def execute_command_plan(
    plan: Mapping[str, Any],
    *,
    runner: Callable[..., Any] | None = None,
    base_env: Mapping[str, str] | None = None,
    allow_mutating_source: bool = False,
) -> dict[str, Any]:
    """Execute a validated command plan with a bounded, no-shell runner.

    ``runner`` is an injectable callable with signature
    ``runner(argv, *, cwd, timeout, env)`` returning a mapping or object with
    ``returncode``, ``stdout``, ``stderr`` (and optional ``timed_out``).  The
    default runner calls ``subprocess.run(..., shell=False, timeout=...)``.
    Execution stops after the first failed step; later steps are reported as
    skipped and never run.  Nothing is committed or deployed.
    """

    assert_safe_command_plan(plan)
    if plan.get("working_copy_required") and not allow_mutating_source:
        raise UnsafeCommandError(
            "plan targets an immutable version snapshot; pass a working copy via "
            "build_npm_command_plan(..., workdir=...) before executing"
        )
    commands = list(plan.get("commands", []))
    root = str(plan.get("cwd") or plan.get("root") or "")
    active_runner = runner if runner is not None else _default_runner
    env = build_runner_env(root, base_env=base_env)
    command_results: list[dict[str, Any]] = []
    failure_reason: str | None = None

    for command in commands:
        name = str(command["name"])
        argv = list(command["argv"])
        cwd = str(command["cwd"])
        timeout = command["timeout_seconds"]
        if failure_reason is not None:
            entry: dict[str, Any] = {
                "name": name,
                "argv": argv,
                "shell": False,
                "cwd": cwd,
                "timeout_seconds": timeout,
                "executed": False,
                "ran": False,
                "skipped": True,
                "skipped_reason": failure_reason,
                "returncode": None,
                "timed_out": False,
                "ok": False,
                "duration_seconds": None,
                "stdout": "",
                "stderr": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
                "errors": [],
                "warnings": [],
                "summary": f"{name} skipped: {failure_reason}",
            }
            if name == "test":
                entry.update({"passed": None, "failed": None, "skipped_count": None, "total": None})
            command_results.append(entry)
            continue

        started = time.monotonic()
        raw_output: Any
        try:
            raw_output = active_runner(
                argv,
                cwd=cwd,
                timeout=float(timeout),
                env=env,
            )
            normalized = _normalize_runner_output(raw_output)
        except subprocess.TimeoutExpired as exc:
            normalized = {
                "returncode": None,
                "stdout": _clean_output(exc.stdout),
                "stderr": _clean_output(exc.stderr),
                "timed_out": True,
                "error": None,
            }
        except Exception as exc:  # runner failures are reported honestly
            normalized = {
                "returncode": None,
                "stdout": "",
                "stderr": f"{type(exc).__name__}: {exc}",
                "timed_out": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        duration = round(time.monotonic() - started, 4)

        stdout_text = normalized["stdout"]
        stderr_text = normalized["stderr"]
        returncode = normalized["returncode"]
        timed_out = normalized["timed_out"]
        error = normalized["error"]

        if name == "build":
            parsed = parse_build_result(
                stdout_text,
                stderr_text,
                returncode=returncode,
                timed_out=timed_out,
                duration_seconds=duration,
                error=error,
            )
        elif name == "test":
            parsed = parse_test_result(
                stdout_text,
                stderr_text,
                returncode=returncode,
                timed_out=timed_out,
                duration_seconds=duration,
                error=error,
            )
        elif name == "install":
            parsed = _parse_install_result(
                stdout_text,
                stderr_text,
                returncode=returncode,
                timed_out=timed_out,
                duration_seconds=duration,
                error=error,
            )
        else:
            parsed = parse_build_result(
                stdout_text,
                stderr_text,
                returncode=returncode,
                timed_out=timed_out,
                duration_seconds=duration,
                error=error,
            )

        entry = {
            "name": name,
            "argv": argv,
            "shell": False,
            "cwd": cwd,
            "timeout_seconds": timeout,
            "executed": True,
            "ran": True,
            "skipped": False,
            "skipped_reason": None,
            "returncode": returncode,
            "timed_out": bool(timed_out),
            "ok": bool(parsed["ok"]),
            "duration_seconds": duration,
            "stdout": _truncate_output(stdout_text),
            "stderr": _truncate_output(stderr_text),
            "stdout_truncated": len(stdout_text) > MAX_OUTPUT_CHARS,
            "stderr_truncated": len(stderr_text) > MAX_OUTPUT_CHARS,
            "errors": list(parsed["errors"]),
            "warnings": list(parsed["warnings"]),
            "summary": parsed["summary"],
        }
        if name == "test":
            entry["passed"] = parsed["passed"]
            entry["failed"] = parsed["failed"]
            entry["skipped_count"] = parsed["skipped"]
            entry["total"] = parsed["total"]
        command_results.append(entry)
        if not entry["ok"]:
            failure_reason = f"{name} failed"

    omitted = {
        str(item.get("name")): str(item.get("reason") or "omitted")
        for item in plan.get("omitted", [])
        if isinstance(item, Mapping) and item.get("name")
    }

    def section(name: str) -> dict[str, Any]:
        found = [item for item in command_results if item["name"] == name]
        if not found:
            reason = omitted.get(name, "not planned")
            return {
                "ran": False,
                "ok": None,
                "skipped_run": True,
                "reason": reason,
                "returncode": None,
                "timed_out": False,
                "errors": [],
                "warnings": [],
                "summary": f"{name} not run: {reason}",
            }
        entry = found[-1]
        data: dict[str, Any] = {
            "ran": entry["ran"],
            "ok": entry["ok"],
            "skipped_run": bool(entry["skipped"]),
            "reason": entry["skipped_reason"] or omitted.get(name),
            "returncode": entry["returncode"],
            "timed_out": entry["timed_out"],
            "duration_seconds": entry["duration_seconds"],
            "errors": list(entry["errors"]),
            "warnings": list(entry["warnings"]),
            "summary": entry["summary"],
        }
        if name == "test":
            data.update(
                {
                    "passed": entry.get("passed"),
                    "failed": entry.get("failed"),
                    "skipped": entry.get("skipped_count"),
                    "total": entry.get("total"),
                }
            )
        return data

    install_section = section("install")
    build_section = section("build")
    test_section = section("test")
    executed = [item for item in command_results if item["executed"]]
    failed_entry = next((item for item in executed if not item["ok"]), None)
    ok = bool(executed) and failed_entry is None
    if not plan.get("available"):
        overall_summary = f"no npm commands available: {plan.get('reason') or 'unavailable'}"
    elif not commands:
        overall_summary = "no npm commands were planned"
    elif ok:
        overall_summary = f"all {len(executed)} npm command(s) passed"
    elif failed_entry is not None:
        overall_summary = failed_entry["summary"]
    else:
        overall_summary = "npm command execution did not complete"

    return {
        "schema": COMMAND_RESULT_SCHEMA,
        "ok": ok,
        "success": ok,
        "project_type": plan.get("project_type"),
        "project_id": plan.get("project_id"),
        "version": plan.get("version"),
        "root": root,
        "source_path": plan.get("source_path"),
        "working_copy_required": bool(plan.get("working_copy_required")),
        "shell": False,
        "commands": command_results,
        "executed_commands": [item["name"] for item in executed],
        "failed_command": failed_entry["name"] if failed_entry is not None else None,
        "install": install_section,
        "build": build_section,
        "test": test_section,
        "summary": overall_summary,
        "local_only": True,
        "public_deployment": False,
        "approval_required_for_public_deployment": True,
        "deployment": _deployment_block(),
        "dependency_policy": dict(plan.get("dependency_policy") or {}),
    }


def run_project_checks(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    workdir: str | os.PathLike[str] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout_seconds: int | float = DEFAULT_TIMEOUT_SECONDS,
    build_timeout_seconds: int | float | None = None,
    test_timeout_seconds: int | float | None = None,
    allow_install: bool = True,
    allow_install_scripts: bool = False,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Detect, plan and execute project npm checks without committing/deploying."""

    plan = build_npm_command_plan(
        project,
        root=root,
        workdir=workdir,
        timeout_seconds=timeout_seconds,
        build_timeout_seconds=build_timeout_seconds,
        test_timeout_seconds=test_timeout_seconds,
        allow_install=allow_install,
        allow_install_scripts=allow_install_scripts,
    )
    return execute_command_plan(plan, runner=runner, base_env=base_env)


def _validate_loopback_host(host: Any) -> str:
    if not isinstance(host, str) or not host.strip():
        raise PreviewPlanError("preview host must be a non-empty string")
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned.casefold() not in LOOPBACK_HOSTS:
        raise PreviewPlanError(
            "preview host must be loopback (127.0.0.1, localhost or ::1)"
        )
    return cleaned


def _validate_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise PreviewPlanError("preview port must be an integer")
    if not (1 <= port <= 65535):
        raise PreviewPlanError("preview port must be between 1 and 65535")
    return port


def _format_url(host: str, port: int, path: str = "/") -> str:
    if not path.startswith("/"):
        path = "/" + path
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{formatted_host}:{port}{path}"


def _validate_health_path(path: Any) -> str:
    if not isinstance(path, str) or not path.strip():
        raise PreviewPlanError("health path must be a non-empty string")
    cleaned = path.strip()
    if "?" in cleaned or "#" in cleaned:
        raise PreviewPlanError("health path must not include a query or fragment")
    if "//" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise PreviewPlanError("health path is unsafe")
    if len(cleaned) > 200 or not _HEALTH_PATH_RE.fullmatch(cleaned):
        raise PreviewPlanError("health path contains unsupported characters")
    return cleaned


def _file_records(view: _SourceView) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    if view.inline is not None:
        for relative in _list_files(view):
            value = view.inline.get(relative)
            if value is None:
                continue
            data = value if isinstance(value, bytes) else value.encode("utf-8")
            records.append(
                {
                    "relative_path": relative,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        return records, sum(int(item["size"]) for item in records)
    if view.path is None:
        return records, 0
    root = view.path
    for relative in _list_files(view):
        file_path = root.joinpath(*relative.split("/"))
        try:
            if _is_link(file_path) or not file_path.is_file():
                continue
            resolved = file_path.resolve(strict=True)
            if resolved != root and not resolved.is_relative_to(root):
                continue
            data = resolved.read_bytes()
        except (OSError, RuntimeError):
            continue
        records.append(
            {
                "relative_path": relative,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return records, sum(int(item["size"]) for item in records)


def _detect_output_dir(view: _SourceView, detection: Mapping[str, Any]) -> str:
    frameworks = set(detection.get("frameworks") or [])
    for relative in detection.get("vite_config_files") or []:
        text = _read_text(view, str(relative)) or ""
        match = re.search(r"""outDir\s*:\s*["']([^"']+)["']""", text)
        if match:
            candidate = match.group(1).replace("\\", "/").strip().strip("/")
            parts = candidate.split("/")
            if (
                candidate
                and not candidate.startswith("/")
                and ":" not in candidate
                and all(part not in {"", ".", ".."} for part in parts)
            ):
                return candidate
    if "react-scripts" in frameworks:
        return "build"
    if "next" in frameworks:
        return "out"
    return "dist"


def _detect_health_path(
    view: _SourceView, files: list[str], explicit: str | None
) -> str:
    if explicit is not None:
        return _validate_health_path(explicit)
    candidates = ("/health", "/healthz", "/status", "/ping", "/ready", "/live")
    found: set[str] = set()
    inspected = 0
    for relative in files:
        if inspected >= 60:
            break
        suffix = Path(relative).suffix.casefold()
        if suffix not in {".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".txt"}:
            continue
        text = _read_text(view, relative)
        inspected += 1
        if not text:
            continue
        for candidate in candidates:
            if candidate in text:
                found.add(candidate)
    for candidate in candidates:
        if candidate in found:
            return candidate
    return "/health"


def _plan_backend_server(
    view: _SourceView,
    detection: Mapping[str, Any],
    *,
    host: str,
    port: int,
) -> dict[str, Any]:
    files = list(detection.get("files") or _list_files(view))
    root_files = {rel.casefold(): rel for rel in files if "/" not in rel}
    frameworks = set(detection.get("frameworks") or [])
    package = detection.get("package_json") or {}
    scripts: dict[str, str] = dict(package.get("scripts") or {})

    def read_roots(names: Sequence[str]) -> str:
        parts: list[str] = []
        for name in names:
            rel = root_files.get(name.casefold())
            if rel is not None:
                parts.append(_read_text(view, rel) or "")
        return "\n".join(parts)

    if "manage.py" in root_files:
        return {
            "available": True,
            "command": [
                sys.executable,
                "manage.py",
                "runserver",
                f"{host}:{port}",
                "--noreload",
            ],
            "framework": "django",
            "entry": root_files["manage.py"],
            "reason": None,
        }

    python_text = read_roots(("main.py", "app.py", "server.py"))
    lowered_python = python_text.casefold()
    python_framework: str | None = None
    if "fastapi" in frameworks or "fastapi" in lowered_python:
        python_framework = "fastapi"
    elif "flask" in frameworks or "flask" in lowered_python:
        python_framework = "flask"
    elif "django" in frameworks:
        python_framework = "django"
    elif any(name in root_files for name in ("app.py", "main.py", "server.py")):
        python_framework = "python"

    if python_framework == "fastapi":
        if "main.py" in root_files:
            module, source_text = "main", _read_text(view, root_files["main.py"]) or ""
        elif "app.py" in root_files:
            module, source_text = "app", _read_text(view, root_files["app.py"]) or ""
        elif "server.py" in root_files:
            module, source_text = "server", _read_text(view, root_files["server.py"]) or ""
        else:
            module, source_text = "main", ""
        match = _FASTAPI_APP_RE.search(source_text)
        attr = match.group(1) if match else "app"
        return {
            "available": True,
            "command": [
                sys.executable,
                "-m",
                "uvicorn",
                f"{module}:{attr}",
                "--host",
                host,
                "--port",
                str(port),
            ],
            "framework": "fastapi",
            "entry": f"{module}.py",
            "reason": None,
        }
    if python_framework == "flask":
        if "app.py" in root_files:
            module, source_text = "app", _read_text(view, root_files["app.py"]) or ""
        elif "main.py" in root_files:
            module, source_text = "main", _read_text(view, root_files["main.py"]) or ""
        else:
            module, source_text = "app", ""
        match = _FLASK_APP_RE.search(source_text)
        attr = match.group(1) if match else "app"
        return {
            "available": True,
            "command": [
                sys.executable,
                "-m",
                "flask",
                "--app",
                f"{module}:{attr}",
                "run",
                "--host",
                host,
                "--port",
                str(port),
            ],
            "framework": "flask",
            "entry": f"{module}.py",
            "reason": None,
        }
    if python_framework == "python":
        for name in ("app.py", "main.py", "server.py"):
            rel = root_files.get(name)
            if rel is not None:
                return {
                    "available": True,
                    "command": [sys.executable, rel],
                    "framework": "python",
                    "entry": rel,
                    "reason": None,
                }

    start_key, start_script = _find_script(scripts, "start")
    dev_key, dev_script = _find_script(scripts, "dev")
    if start_key is not None and start_script and start_script.strip():
        return {
            "available": True,
            "command": ["npm", "run", start_key],
            "framework": "node",
            "entry": None,
            "reason": None,
        }
    if dev_key is not None and dev_script and dev_script.strip():
        return {
            "available": True,
            "command": ["npm", "run", dev_key],
            "framework": "node",
            "entry": None,
            "reason": None,
        }
    for name in ("server.js", "server.mjs", "server.cjs", "app.js", "index.js"):
        rel = root_files.get(name)
        if rel is not None and Path(rel).suffix.casefold() in {".js", ".mjs", ".cjs"}:
            return {
                "available": True,
                "command": ["node", rel],
                "framework": "node",
                "entry": rel,
                "reason": None,
            }
    return {
        "available": False,
        "command": None,
        "framework": "unknown",
        "entry": None,
        "reason": "no runnable backend server command detected",
    }


def build_preview_plan(
    project: Mapping[str, Any] | str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    health_path: str | None = None,
) -> dict[str, Any]:
    """Return a local-only preview plan for static, React/Vite or backend projects.

    The plan is descriptive and side-effect free: it starts no server, writes
    no files, makes no network requests and never deploys publicly.  Hosts are
    restricted to loopback.  Backend plans include a loopback health-check
    description (``performed: false``).
    """

    view = _resolve_view(project, root=root, require_version=True)
    if view.path is None:
        raise PreviewPlanError("preview plan requires a project directory")
    detection = _detect_view(view)
    project_type = detection["project_type"]
    validated_host = _validate_loopback_host(host)
    package = detection["package_json"]
    frameworks = set(detection["frameworks"])
    default_port = 4173 if project_type == "react" and "vite" in frameworks else 8000
    chosen_port = _validate_port(port if port is not None else default_port)

    files = _list_files(view)
    file_records, total_bytes = _file_records(view)
    metadata = view.metadata
    project_id = metadata.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        project_id = view.path.name
    version = metadata.get("current_version")
    if not isinstance(version, int) or isinstance(version, bool):
        version = None

    plan: dict[str, Any] = {
        "schema": PREVIEW_PLAN_SCHEMA,
        "project_type": project_type,
        "project_id": project_id,
        "owner_key": metadata.get("owner_key"),
        "title": metadata.get("title") or project_id,
        "version": version,
        "sequence": version,
        "source_path": str(view.path),
        "files": file_records,
        "file_count": len(file_records),
        "total_bytes": total_bytes,
        "local_only": True,
        "public_deployment": False,
        "approval_required_for_public_deployment": True,
        "deployment": _deployment_block(),
    }

    if project_type == "react":
        scripts: dict[str, str] = dict(package.get("scripts") or {})
        build_key, build_script = _find_script(scripts, "build")
        preview_key, preview_script = _find_script(scripts, "preview")
        is_vite = "vite" in frameworks
        output_dir = _detect_output_dir(view, detection)
        output_path = view.path / Path(*output_dir.split("/"))
        output_exists = False
        entry_exists = False
        if not _is_link(output_path) and output_path.is_dir():
            output_exists = True
            entry_exists = (output_path / "index.html").is_file()
        build_command = (
            ["npm", "run", build_key]
            if build_key is not None and build_script and build_script.strip()
            else None
        )
        build_section = {
            "required": True,
            "available": build_command is not None or output_exists,
            "command": build_command,
            "output_dir": output_dir,
            "output_path": str(output_path),
            "output_exists": output_exists,
            "entry": "index.html" if entry_exists else None,
        }
        if (
            is_vite
            and preview_key is not None
            and preview_script
            and preview_script.strip()
        ):
            preview_mode = "vite_preview"
            preview_command: list[str] | None = [
                "npm",
                "run",
                preview_key,
                "--",
                "--host",
                validated_host,
                "--port",
                str(chosen_port),
                "--strictPort",
            ]
            preview_available = True
            preview_url: str | None = _format_url(
                validated_host, chosen_port, "/"
            )
            preview_note = (
                "Runs the project's Vite preview script on loopback after build; "
                "not started by this plan."
            )
        else:
            chosen_port = 8000
            preview_mode = (
                "vite_static_preview" if is_vite else "react_static_preview"
            )
            preview_command = [
                sys.executable,
                "-m",
                "http.server",
                str(chosen_port),
                "--bind",
                validated_host,
                "--directory",
                str(output_path),
            ]
            preview_available = output_exists or build_command is not None
            preview_url = (
                _format_url(validated_host, chosen_port, "/")
                if preview_available
                else None
            )
            preview_note = (
                "Serves the built output directory on loopback after `npm run build`; "
                "not started by this plan."
            )
        plan["build"] = build_section
        plan["preview"] = {
            "mode": preview_mode,
            "available": bool(preview_available),
            "root": str(output_path),
            "source_root": str(view.path),
            "entry": "index.html" if entry_exists else None,
            "host": validated_host,
            "port": chosen_port,
            "url": preview_url,
            "command": preview_command if preview_available else None,
            "loopback_only": True,
            "requires_build": True,
            "build": build_section,
            "output_dir": output_dir,
            "output_path": str(output_path),
            "output_exists": output_exists,
            "note": preview_note,
        }
    elif project_type == "backend":
        server = _plan_backend_server(
            view, detection, host=validated_host, port=chosen_port
        )
        resolved_health_path = _detect_health_path(view, files, health_path)
        health_url = _format_url(
            validated_host, chosen_port, resolved_health_path
        )
        health_check = {
            "schema": HEALTH_CHECK_SCHEMA,
            "enabled": True,
            "performed": False,
            "url": health_url,
            "path": resolved_health_path,
            "method": "GET",
            "host": validated_host,
            "port": chosen_port,
            "loopback_only": True,
            "timeout_seconds": 5,
            "max_attempts": 10,
            "interval_seconds": 1.0,
            "expect_status": 200,
            "startup_command": server["command"],
            "note": (
                "Planned loopback health check only; no server is started and no "
                "request is made by this planner."
            ),
        }
        plan["health_check"] = health_check
        plan["preview"] = {
            "mode": "backend_health",
            "available": bool(server["available"]),
            "root": str(view.path),
            "entry": None,
            "host": validated_host,
            "port": chosen_port,
            "url": health_url if server["available"] else None,
            "health_url": health_url,
            "command": server["command"],
            "server_framework": server["framework"],
            "loopback_only": True,
            "requires_startup": bool(server["available"]),
            "health_check": health_check,
            "reason": server["reason"],
            "note": (
                "Starts the backend on loopback and checks the health endpoint; "
                "not executed by this plan."
            ),
        }
    else:
        index_present = "index.html" in {
            rel.casefold() for rel in files if "/" not in rel
        }
        plan["preview"] = {
            "mode": "local_static",
            "available": index_present,
            "root": str(view.path),
            "entry": "index.html" if index_present else None,
            "host": validated_host,
            "port": chosen_port,
            "url": (
                _format_url(validated_host, chosen_port, "/")
                if index_present
                else None
            ),
            "command": (
                [
                    sys.executable,
                    "-m",
                    "http.server",
                    str(chosen_port),
                    "--bind",
                    validated_host,
                    "--directory",
                    str(view.path),
                ]
                if index_present
                else None
            ),
            "loopback_only": True,
        }

    return plan


def _response_status(response: Any) -> int | None:
    if isinstance(response, Mapping):
        value = response.get("status", response.get("status_code"))
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None
    for attr in ("status", "status_code"):
        if hasattr(response, attr):
            value = getattr(response, attr)
            if callable(value):
                try:
                    value = value()
                except Exception:  # status probe is best effort
                    value = None
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            value = getcode()
        except Exception:  # status probe is best effort
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    if isinstance(response, int) and not isinstance(response, bool):
        return response
    return None


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # close is best effort
            pass


def _default_health_opener(url: str, *, timeout: float) -> Any:
    return urllib.request.urlopen(url, timeout=timeout)


def _extract_health_target(
    target: Mapping[str, Any] | str,
) -> dict[str, Any]:
    if isinstance(target, str):
        return {"url": target}
    if not isinstance(target, Mapping):
        raise HealthCheckError("health check target must be a URL or preview plan")
    candidate: Any = None
    if isinstance(target.get("health_check"), Mapping):
        candidate = target["health_check"]
    elif isinstance(target.get("preview"), Mapping) and isinstance(
        target["preview"].get("health_check"), Mapping
    ):
        candidate = target["preview"]["health_check"]
    elif isinstance(target.get("url"), str):
        candidate = target
    if not isinstance(candidate, Mapping) or not isinstance(candidate.get("url"), str):
        raise HealthCheckError("health check plan is missing a URL")
    return dict(candidate)


def _validate_health_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HealthCheckError("health check URL must be an http(s) URL")
    hostname = parsed.hostname
    if hostname.casefold() not in LOOPBACK_HOSTS:
        raise HealthCheckError("health check URL must target loopback only")
    if parsed.username or parsed.password:
        raise HealthCheckError("health check URL must not include credentials")
    return url


def run_backend_health_check(
    target: Mapping[str, Any] | str,
    *,
    opener: Callable[..., Any] | None = None,
    timeout_seconds: float | None = None,
    max_attempts: int | None = None,
    interval_seconds: float | None = None,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Perform a loopback-only backend health check with an injectable opener.

    ``target`` may be a preview plan (with ``health_check``), a health-check
    mapping, or a URL string.  Non-loopback hosts are rejected.  ``opener`` is
    called as ``opener(url, timeout=timeout)`` and may return an object with
    ``status``/``getcode()``, a mapping with ``status``, or an integer status.
    """

    health = _extract_health_target(target)
    url = _validate_health_url(str(health["url"]))
    timeout_value = timeout_seconds if timeout_seconds is not None else health.get("timeout_seconds", 5)
    attempts_value = max_attempts if max_attempts is not None else health.get("max_attempts", 10)
    interval_value = interval_seconds if interval_seconds is not None else health.get("interval_seconds", 1.0)
    if isinstance(timeout_value, bool) or not isinstance(timeout_value, (int, float)):
        raise HealthCheckError("health check timeout must be a number")
    timeout = float(timeout_value)
    if not (0.1 <= timeout <= 60):
        raise HealthCheckError("health check timeout must be between 0.1 and 60 seconds")
    if isinstance(attempts_value, bool) or not isinstance(attempts_value, int):
        raise HealthCheckError("health check max_attempts must be an integer")
    if not (1 <= attempts_value <= 60):
        raise HealthCheckError("health check max_attempts must be between 1 and 60")
    if isinstance(interval_value, bool) or not isinstance(interval_value, (int, float)):
        raise HealthCheckError("health check interval must be a number")
    interval = float(interval_value)
    if not (0 <= interval <= 10):
        raise HealthCheckError("health check interval must be between 0 and 10 seconds")
    expect_status = health.get("expect_status", 200)
    if isinstance(expect_status, bool) or not isinstance(expect_status, int):
        expect_status = 200
    active_opener = opener if opener is not None else _default_health_opener
    active_sleep = sleep if sleep is not None else time.sleep
    attempts: list[dict[str, Any]] = []
    last_status: int | None = None
    ok = False

    for attempt_number in range(1, attempts_value + 1):
        status: int | None = None
        error: str | None = None
        try:
            response = active_opener(url, timeout=timeout)
            status = _response_status(response)
            _close_response(response)
            last_status = status
            ok = status == expect_status
        except Exception as exc:  # network errors are reported honestly
            error = f"{type(exc).__name__}: {exc}"
            ok = False
        attempts.append(
            {
                "attempt": attempt_number,
                "ok": ok,
                "status": status,
                "error": error,
            }
        )
        if ok:
            break
        if attempt_number < attempts_value and interval > 0:
            active_sleep(interval)

    return {
        "schema": HEALTH_CHECK_SCHEMA,
        "ok": ok,
        "url": url,
        "method": "GET",
        "attempt_count": len(attempts),
        "attempts": attempts,
        "status": last_status,
        "performed": True,
        "local_only": True,
        "public_deployment": False,
        "note": "Loopback health check only; no public deployment.",
    }


def _format_prior_files(prior_files: Any, view: _SourceView) -> list[str]:
    if prior_files is None:
        return _list_files(view)[:MAX_INLINE_LISTING]
    if isinstance(prior_files, Mapping):
        raw_items: list[Any] = list(prior_files.keys())
    elif isinstance(prior_files, (str, os.PathLike)):
        raw_items = [prior_files]
    else:
        try:
            raw_items = list(prior_files)
        except TypeError as exc:
            raise CodingReactError("prior_files must be a sequence or mapping") from exc
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if isinstance(item, Mapping):
            value = item.get("relative_path") or item.get("path") or item.get("name")
        else:
            value = item
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
        if not isinstance(value, str):
            continue
        cleaned = value.replace("\\", "/").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
        if len(result) >= MAX_INLINE_LISTING:
            break
    return sorted(result)


def build_followup_prompt(
    project: Mapping[str, Any] | str | os.PathLike[str],
    instruction: str,
    prior_files: Any = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> str:
    """Build a follow-up prompt that preserves versions and guides the project type.

    Reuses ``coding_pipeline.build_project_prompt`` for workspace projects
    (existing file list, manifest contract, immutable version rules) and falls
    back to an equivalent prompt for plain project directories.  Appended
    guidance covers the detected project type and explicitly requires keeping
    every prior committed version untouched.
    """

    if not isinstance(instruction, str) or not instruction.strip():
        raise CodingReactError("instruction is required")
    cleaned_instruction = instruction.strip()
    view = _resolve_view(project, root=root, require_version=False)
    detection = _detect_view(view)
    files = _format_prior_files(prior_files, view)

    base: str | None = None
    try:
        base = coding_pipeline.build_project_prompt(
            project, cleaned_instruction, prior_files
        )
    except (
        ProjectWorkspaceError,
        coding_pipeline.CodingPipelineError,
        CodingReactError,
        OSError,
        ValueError,
    ):
        base = None

    if base is None:
        listing = (
            "\n".join(f"- {path}" for path in files)
            if files
            else "- (no existing files recorded)"
        )
        base = (
            "You are continuing an existing Sahayak coding project. Edit the existing "
            "files in place; do not create a new project and do not start over from "
            "scratch.\n\n"
            f"Owner follow-up instruction:\n{cleaned_instruction}\n\n"
            f"Existing project files (current baseline):\n{listing}\n\n"
            "Edit the existing files in place in a working copy of the current version, "
            "then return a JSON worker manifest with:\n"
            '- "ok" (boolean), "summary" (string), "spend" (object), "partial" '
            '(boolean), "partial_reason" (string or null) and "artifacts" (list).\n'
            '- Each artifact entry must include: "path" (absolute host path of the '
            'file), "relative_path" (POSIX path inside the project), "size" (bytes) '
            'and "sha256" (64 lowercase hex characters).\n'
            "- List every file that should exist in the new committed version, "
            "including unchanged files from the baseline; files omitted from the "
            "manifest are not part of the new version.\n"
            "- Only include safe, non-empty, non-credential project files. Never "
            "include .env files, keys, tokens, secrets or credentials.\n"
            "- Do not modify versions/, project.json or current. The pipeline commits "
            "a new immutable version from your manifest.\n"
            "- Run the relevant build/tests and report honestly what actually ran and "
            "whether it passed. Do not deploy or publish externally; that requires "
            "explicit owner approval.\n"
        )

    metadata = view.metadata
    current = metadata.get("current_version")
    sequences: list[int] = []
    raw_versions = metadata.get("versions")
    if isinstance(raw_versions, list):
        for entry in raw_versions:
            if isinstance(entry, Mapping):
                seq = entry.get("sequence", entry.get("version"))
                if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1:
                    sequences.append(seq)
    sequences = sorted(set(sequences))
    if isinstance(current, int) and not isinstance(current, bool) and current >= 1:
        versions_text = ", ".join(str(seq) for seq in sequences) or str(current)
        version_line = (
            f"Current committed version: {current}; committed versions: {versions_text}."
        )
    else:
        version_line = "Current committed version: none yet."

    project_type = detection["project_type"]
    frameworks = ", ".join(detection["frameworks"]) or project_type
    if project_type == "react":
        type_guidance = (
            "- Keep the existing React/Vite/package.json structure and scripts unless "
            "the instruction explicitly changes them.\n"
            "- If dependencies change, update package.json (and package-lock.json when "
            "present) consistently; use only project-local npm dependencies.\n"
            "- Do not add global installs, CDN-hosted runtime scripts, remote fonts or "
            "runtime network fetches; do not commit node_modules or build output unless "
            "explicitly required.\n"
            "- Run the project's build and tests and report actual results honestly; "
            "failed, skipped or timed-out steps must be reported as such.\n"
        )
    elif project_type == "backend":
        type_guidance = (
            "- Keep the existing server entry point, configuration and health endpoint "
            "working; preserve environment-variable based secrets and never commit "
            "secrets or .env files.\n"
            "- Update requirements/pyproject/package.json consistently with code "
            "changes; use project-local dependencies only.\n"
            "- Run available tests and a local loopback health check; report actual "
            "results honestly.\n"
        )
    else:
        type_guidance = (
            "- Keep index.html and its local relative assets working; no external CDNs "
            "or absolute local paths.\n"
            "- Preserve the existing structure unless the instruction explicitly "
            "changes it.\n"
        )

    return (
        f"{base}\n\n"
        f"Detected project type: {project_type} ({frameworks}).\n"
        f"{version_line}\n"
        "Version preservation requirements:\n"
        "- Preserve every committed version unchanged; never modify, delete, move or "
        "overwrite versions/<n>, project.json or current.\n"
        "- Commit this follow-up as a new immutable version (the next sequence) and "
        "keep earlier versions available for rollback.\n"
        "- Do not deploy or publish externally; public deployment requires explicit "
        "owner approval.\n"
        f"Project-type guidance ({project_type}):\n{type_guidance}"
    )


# Intuitive aliases for callers that prefer shorter or alternate names.
detect_project = detect_project_type
plan_npm_commands = build_npm_command_plan
build_command_plan = build_npm_command_plan
run_command_plan = execute_command_plan
build_react_preview_plan = build_preview_plan
build_react_followup_prompt = build_followup_prompt
check_backend_health = run_backend_health_check

__all__ = [
    "COMMAND_PLAN_SCHEMA",
    "COMMAND_RESULT_SCHEMA",
    "DEFAULT_TIMEOUT_SECONDS",
    "DETECTION_SCHEMA",
    "HEALTH_CHECK_SCHEMA",
    "LOOPBACK_HOSTS",
    "MAX_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "PREVIEW_PLAN_SCHEMA",
    "CodingReactError",
    "CommandPlanError",
    "HealthCheckError",
    "PreviewPlanError",
    "UnsafeCommandError",
    "assert_safe_command_plan",
    "assert_safe_npm_argv",
    "build_command_plan",
    "build_followup_prompt",
    "build_npm_command_plan",
    "build_preview_plan",
    "build_react_followup_prompt",
    "build_react_preview_plan",
    "build_runner_env",
    "check_backend_health",
    "detect_project",
    "detect_project_type",
    "execute_command_plan",
    "parse_build_result",
    "parse_test_result",
    "plan_npm_commands",
    "project_local_env",
    "run_backend_health_check",
    "run_command_plan",
    "run_project_checks",
    "validate_npm_command",
]
