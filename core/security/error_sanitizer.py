"""Sanitise provider error text before it is logged or shown.

Two passes, because either alone is insufficient (QA-verified):

1. the exact key, if the provider echoed it verbatim;
2. every key-shaped token, which also catches the masked form providers use
   (``sk-abc123****...wxyz``) - this is the case that leaked on 2026-12-14.
"""

from __future__ import annotations

import re

# Provider error text can echo a KEY IN MASKED FORM (e.g. OpenAI's
# ``sk-DNjTz****...rkCR``). Replacing the exact key therefore misses it, so any
# key-shaped token is masked wholesale, asterisks and tail included.
_KEY_SHAPED = re.compile(r"(?:sk-[^\s]{4,}|AIza[^\s]{10,}|thk_[^\s]{6,})")


def sanitize_error(text: str, key: str = "", *, limit: int = 300) -> str:
    """Strip credentials from provider error text before printing or logging."""
    cleaned = text.replace(key, "***") if key else text
    cleaned = _KEY_SHAPED.sub("***", cleaned)
    return cleaned[:limit]


def redact(secret: str) -> str:
    """Render a key for diagnostics WITHOUT revealing any character of it."""
    if not secret:
        return "<absent>"
    return f"<set: {len(secret)} chars>"
