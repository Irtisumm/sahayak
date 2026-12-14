"""Load benchmark credentials from ``benchmarks/cloud/.env.bench``.

The file is git-ignored and ACL-restricted to the owner's Windows account. This
module exists so the smoke scripts share one parser and, critically, so that no
script ever prints, logs, or echoes a value it reads here.

Precedence: a real environment variable always wins over the file, so a CI-style
``GEMINI_API_KEY=... python smoke_gemini.py`` still works.

Values are returned to callers; they are never rendered. Sanitising lives in
``core.security.error_sanitizer`` (the single source used by the router too);
this module re-exports :func:`redact` / :func:`sanitize_error` for the
benchmark scripts.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from core.security.error_sanitizer import redact, sanitize_error

BENCH_ENV_PATH: Final = Path(__file__).resolve().parent / ".env.bench"


def load_bench_env(path: Path | None = None) -> dict[str, str]:
    """Parse ``KEY=value`` lines. Missing file is not an error (env may be used)."""
    target = path or BENCH_ENV_PATH
    values: dict[str, str] = {}
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value:
            values[key] = value
    return values


def resolve(name: str, path: Path | None = None) -> str:
    """Return the key from the environment first, then from the bench file."""
    from_env = os.environ.get(name, "").strip()
    if from_env:
        return from_env
    return load_bench_env(path).get(name, "")


__all__ = ["BENCH_ENV_PATH", "load_bench_env", "redact", "resolve", "sanitize_error"]
