"""Shared helpers for the Phase 6 local acceptance harness.

This module is intentionally standard-library only. It never reads credential,
environment, active ledger, token, or database files from the release root; it
only records their paths so gates can fail explicitly on their presence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HARNESS_REL_PREFIXES = (
    "deploy/cloud/qa/",
    "tests/phase06_qa/",
    "docs/phase06/qa.md",
)
QA_SCHEMA = "sahayak.phase06.qa.v1"

# Directories not useful for static inspection (and possibly huge).
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".idea",
    ".vscode",
}

TEXT_SUFFIXES = {
    "",
    ".py",
    ".md",
    ".rst",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".cmd",
    ".service",
    ".timer",
    ".target",
    ".path",
    ".mount",
    ".socket",
    ".env",
    ".example",
    ".dockerignore",
    ".gitignore",
    ".gitattributes",
    ".sql",
    ".lock",
}

MAX_TEXT_BYTES = 512 * 1024

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key_block",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("openai_openrouter_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
)

# Redact broadly before any detail is written to JSON/stdout.
REDACT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")),
    ("telegram_token", re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")),
    ("provider_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{12,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY))"
            r"\s*[:=]\s*(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+)"
        ),
    ),
    (
        "credential_url",
        re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+):([^@\s/]+)@"),
    ),
)


@dataclass(slots=True)
class Redactor:
    """Replaces credential-shaped substrings in any emitted text."""

    hits: int = 0

    def redact(self, value: Any) -> str:
        text = str(value)
        for name, pattern in REDACT_PATTERNS:
            if name == "secret_assignment":

                def _assignment(match: re.Match[str]) -> str:
                    key = match.group(1)
                    raw = match.group(2)
                    inner = raw.strip("\"'")
                    if _is_placeholder_secret(inner, key=key):
                        return match.group(0)
                    self.hits += 1
                    return f"{key}=<REDACTED:assignment>"

                text = pattern.sub(_assignment, text)
            elif name == "credential_url":

                def _url(match: re.Match[str]) -> str:
                    value_inner = match.group(2)
                    if value_inner.lower() in {"sahayak", "password", "secret", "example"}:
                        return match.group(0)
                    self.hits += 1
                    return f"{match.group(1)}:<REDACTED:password>@"

                text = pattern.sub(_url, text)
            else:

                def _replace(match: re.Match[str], label: str = name) -> str:
                    self.hits += 1
                    return f"<REDACTED:{label}>"

                text = pattern.sub(_replace, text)
        return text

    def redact_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.redact_obj(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_obj(item) for item in value]
        if isinstance(value, dict):
            return {str(k): self.redact_obj(v) for k, v in value.items()}
        return value


PLACEHOLDER_TOKENS = (
    "changeme",
    "change-me",
    "placeholder",
    "example",
    "your_",
    "your-",
    "dummy",
    "fake",
    "test",
    "redacted",
    "replace",
    "todo",
    "xxx",
    "****",
)
PLACEHOLDER_SECRET_NAMES = {
    "sahayak",
    "postgres",
    "redis",
    "password",
    "secret",
    "demo",
    "dev",
}


def _is_placeholder_secret(value: str, *, key: str = "") -> bool:
    cleaned = value.strip().strip("\"'").strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in PLACEHOLDER_SECRET_NAMES:
        return True
    if "redacted" in low or "<" in low or "${" in low or "$(" in low or low.startswith("$"):
        return True
    if any(token in low for token in PLACEHOLDER_TOKENS):
        return True
    if key and key.lower().startswith(("r2_", "aws_")):
        return True if low in {"minioadmin", "localhost"} else False
    return False


def rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.name


def is_harness_owned(rel: str) -> bool:
    return any(
        rel == prefix.rstrip("/") or rel.startswith(prefix) for prefix in HARNESS_REL_PREFIXES
    )


def is_forbidden_env_name(name: str) -> bool:
    low = name.lower()
    if low == ".env.example" or low.endswith(".env.example"):
        return False
    if low in {"env.example", ".env.sample"}:
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    if low.endswith(".env"):
        return True
    return False


def is_sensitive_path(rel: str) -> bool:
    """True for paths the harness must never open (names only are inspected)."""
    if is_harness_owned(rel):
        return False
    path = Path(rel)
    name = path.name
    low = name.lower()
    if is_forbidden_env_name(low):
        return True
    # Key material / credential stores.
    if path.suffix.lower() in {".pem", ".key", ".p12", ".pfx", ".kdbx", ".jks"}:
        return True
    if low in {"id_rsa", "id_ed25519", "id_ecdsa", ".netrc", ".pypirc"}:
        return True
    if re.search(
        r"(?:^|[._-])(?:token|secret|credential|credentials|password|passwd)(?:[._-]|$)", low
    ):
        if path.suffix.lower() not in {".py", ".md", ".rst"} or low.endswith(".token"):
            return True
    if path.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}:
        return True
    if low.endswith(".lock") and "budget" in low:
        return True
    # Known active/fixed budget ledger material is never read by QA.
    if path.suffix.lower() == ".json" and any(marker in low for marker in ("budget", "ledger")):
        return True
    if ".auth.json" in low:
        return True
    # Runtime state directories should never be read from a release root.
    top = rel.split("/", 1)[0]
    if top in {"data", "var", "backups", "logs", "workspace"}:
        return True
    return False


@dataclass(slots=True)
class FileRef:
    rel: str
    path: Path
    size: int
    suffix: str

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(slots=True)
class ReleaseIndex:
    root: Path
    files: list[FileRef] = field(default_factory=list)
    symlinks: list[tuple[str, str]] = field(default_factory=list)  # (rel, target)
    skipped_dirs: list[str] = field(default_factory=list)

    def by_rel(self) -> dict[str, FileRef]:
        return {item.rel: item for item in self.files}

    def text_files(self, *, include_sensitive: bool = False) -> list[FileRef]:
        result: list[FileRef] = []
        for item in self.files:
            if not include_sensitive and is_sensitive_path(item.rel):
                continue
            if not _looks_text(item):
                continue
            if item.size > MAX_TEXT_BYTES:
                continue
            result.append(item)
        return result

    def read_text(self, item: FileRef | str) -> str:
        ref = item if isinstance(item, FileRef) else self.by_rel()[item]
        if is_sensitive_path(ref.rel):
            raise ValueError(f"refusing to read sensitive path: {ref.rel}")
        return safe_read_text(ref.path, root=self.root)

    def find_text(
        self,
        predicate: Any,
        *,
        include_harness: bool = False,
        include_sensitive: bool = False,
    ) -> list[tuple[FileRef, str]]:
        matches: list[tuple[FileRef, str]] = []
        for item in self.text_files(include_sensitive=include_sensitive):
            if not include_harness and is_harness_owned(item.rel):
                continue
            text = self.read_text(item)
            if predicate(item, text):
                matches.append((item, text))
        return matches


def _looks_text(item: FileRef) -> bool:
    name = item.path.name
    if name.startswith("Dockerfile") or name == "Makefile":
        return True
    if item.suffix.lower() in TEXT_SUFFIXES:
        return True
    return False


def safe_read_text(path: Path, *, root: Path) -> str:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"path escapes release root: {path}")
    data = resolved.read_bytes()
    if b"\x00" in data[:8192]:
        return ""
    return data.decode("utf-8", errors="replace")


def build_index(root: Path) -> ReleaseIndex:
    index = ReleaseIndex(root=root.resolve())
    stack = [index.root]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            entry_path = Path(entry.path)
            rel = rel_posix(entry_path, index.root)
            if entry.is_symlink():
                try:
                    target = os.readlink(entry_path)
                except OSError:
                    target = "<unreadable>"
                index.symlinks.append((rel, target))
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIP_DIRS or entry.name.endswith(".egg-info"):
                    index.skipped_dirs.append(rel)
                    continue
                stack.append(entry_path)
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            index.files.append(
                FileRef(
                    rel=rel,
                    path=entry_path,
                    size=stat.st_size,
                    suffix=entry_path.suffix.lower(),
                )
            )
    index.files.sort(key=lambda item: item.rel)
    return index


def validate_paths(release_root: Path, work_dir: Path) -> tuple[Path, Path]:
    """Validate and return resolved release root / new empty work directory."""
    root = Path(release_root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("--release-root must be a directory")
    candidate = Path(work_dir).expanduser()
    if candidate.is_symlink():
        raise ValueError("--work-dir must not be a symlink")
    if candidate.exists() and not candidate.is_dir():
        raise ValueError("--work-dir exists and is not a directory")
    if not candidate.exists() and not candidate.parent.exists():
        raise ValueError("--work-dir parent directory must exist")
    work = candidate.resolve(strict=candidate.exists())
    if work == root:
        raise ValueError("--work-dir must differ from --release-root")
    if work.is_relative_to(root):
        raise ValueError("--work-dir must be outside --release-root")
    if root.is_relative_to(work):
        raise ValueError("--release-root must not be inside --work-dir")
    if work.parent == work:
        raise ValueError("--work-dir must not be a filesystem root")
    if work == Path.home().resolve():
        raise ValueError("--work-dir must not be the user home directory")
    if candidate.exists() and any(candidate.iterdir()):
        raise ValueError("--work-dir must be new and empty")
    return root, work


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_subprocess_env(
    release_root: Path,
    *,
    extra: dict[str, str] | None = None,
    pythonpath_entries: list[Path] | None = None,
) -> dict[str, str]:
    """Build a minimal environment with no inherited credentials."""
    keep = {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "SYSTEMDRIVE",
        "OS",
        "PATHEXT",
        "PATH",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
        "CI",
    }
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in keep:
            env[key] = value
    # Explicitly remove all known credential/configuration families even if a
    # platform injected them into a kept slot.
    for key in list(env):
        upper = key.upper()
        if any(
            marker in upper
            for marker in (
                "TOKEN",
                "SECRET",
                "API_KEY",
                "PASSWORD",
                "PASSWD",
                "OPENROUTER",
                "OPENAI",
                "GEMINI",
                "TOKEN_HARBOR",
                "R2_",
                "AWS_",
                "HERMES",
                "SAHAYAK_",
                "TELEGRAM_",
                "REDIS",
                "DATABASE",
                "QUEUE_BACKEND",
                "LLM_",
            )
        ):
            env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["SAHAYAK_QA"] = "1"
    entries = [str(release_root)]
    for item in pythonpath_entries or []:
        entries.append(str(item))
    existing = env.get("PYTHONPATH")
    if existing:
        env["PYTHONPATH"] = os.pathsep.join([*entries, existing])
    elif entries:
        env["PYTHONPATH"] = os.pathsep.join(entries)
    if extra:
        for key, value in extra.items():
            env[key] = value
    return env


@dataclass(slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def run_command(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 120.0,
) -> CommandResult:
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            returncode=124,
            stdout=str(exc.stdout or ""),
            stderr=str(exc.stderr or ""),
            timed_out=True,
        )
    except OSError as exc:
        return CommandResult(returncode=127, stdout="", stderr=str(exc))
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def make_check(name: str, passed: bool, detail: str = "") -> dict[str, Any]:
    return {"name": name, "status": "PASS" if passed else "FAIL", "detail": detail}


def make_result(
    gate_id: str,
    title: str,
    layer: str,
    checks: list[dict[str, Any]],
    *,
    evidence: list[str] | None = None,
    status_override: str | None = None,
    detail: str = "",
    required_for_deployment: bool = True,
) -> dict[str, Any]:
    if status_override is not None:
        status = status_override
    elif all(check["status"] == "PASS" for check in checks):
        status = "PASS"
    else:
        status = "FAIL"
    return {
        "id": gate_id,
        "title": title,
        "layer": layer,
        "status": status,
        "required_for_deployment": required_for_deployment,
        "detail": detail,
        "checks": checks,
        "evidence": evidence or [],
    }


def write_json_atomic(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def load_json_safely(path: Path) -> tuple[Any | None, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def python_info(python: Path) -> dict[str, Any]:
    return {
        "executable": str(python),
        "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
