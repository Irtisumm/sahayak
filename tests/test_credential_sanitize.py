"""Regression: provider error text must never print a credential.

The 2026-12-14 OpenAI smoke test failed auth and the provider echoed
``sk-DNjTz****…rkCR``. Replacing the exact key missed it because the echo is
MASKED, so the tail characters survived. These tests lock the two-pass fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

WT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

from _creds import redact, sanitize_error  # type: ignore[import-not-found]  # noqa: E402

REAL_LOOKING = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"


def test_exact_key_is_masked() -> None:
    text = f"Incorrect API key provided: {REAL_LOOKING}"
    out = sanitize_error(text, REAL_LOOKING)
    assert REAL_LOOKING not in out
    assert "***" in out


def test_masked_provider_echo_is_masked_without_knowing_the_key() -> None:
    # The exact shape OpenAI returned: prefix, asterisks, last four characters.
    text = "OpenAIException - Incorrect API key provided: sk-DNjTz***************************************rkCR."
    out = sanitize_error(text, "")
    assert "rkCR" not in out
    assert "DNjTz" not in out
    assert "***" in out


def test_google_style_key_is_masked() -> None:
    text = "API key not valid: AIzaSyD-1234567890abcdefghijklmnop"
    out = sanitize_error(text, "")
    assert "AIzaSyD" not in out
    assert "***" in out


def test_redact_reveals_no_characters() -> None:
    rendered = redact(REAL_LOOKING)
    assert rendered == f"<set: {len(REAL_LOOKING)} chars>"
    assert REAL_LOOKING[-4:] not in rendered
    assert redact("") == "<absent>"
