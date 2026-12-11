"""Verify the read-only constitution (PROJECT_PLAN.md 8.3 / Step 2 B6)."""

from __future__ import annotations

import hashlib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def verify_constitution(root: Path | None = None) -> None:
    """Raise ``RuntimeError`` if ``prompts/constitution.txt`` was tampered with."""
    base = root or _REPO_ROOT
    data = (base / "prompts" / "constitution.txt").read_bytes()
    # Normalise line endings so CRLF checkouts still match the LF-derived hash.
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    expected_file = base / "prompts" / "constitution.sha256"
    expected = expected_file.read_text(encoding="utf-8").strip()
    actual = hashlib.sha256(normalized).hexdigest()
    if actual != expected:
        raise RuntimeError(
            "constitution.txt hash mismatch — refusing to start "
            f"(expected {expected}, got {actual})"
        )
