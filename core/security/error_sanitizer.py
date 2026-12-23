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


_CREDENTIAL_NAMES = (
    r"api[-_ ]?key|apikey|client[-_ ]?secret|secret[-_ ]?key|secretkey|"
    r"access[-_ ]?token|refresh[-_ ]?token|auth[-_ ]?token|token|"
    r"password|passwd|secret|credential|authorization|private[-_ ]?key|key"
)
_CREDENTIAL_ASSIGNMENT = re.compile(rf"(?i)\b({_CREDENTIAL_NAMES})\b(\s*[:=]\s*)([^\s,;]+)")
_BEARER_HEADER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_PROVIDER_ADD_SUFFIX = re.compile(r"(?i)(/provider\s+add\b)(.*)$")
_PROVIDER_ADD_SAFE_KEYS = frozenset(
    {
        "name",
        "provider_type",
        "base_url",
        "model",
        "context_window",
        "max_output_tokens",
        "timeout_seconds",
        "concurrency_limit",
    }
)
_PROVIDER_TOKEN = re.compile(r"(?<!\S)([^\s=]+)=([^\s]+)")
_SAFE_SECRET_REF = re.compile(r"^(?:vault|secret)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")


def _redact_provider_token(match: re.Match[str]) -> str:
    key = match.group(1).lower()
    value = match.group(2)
    if key in _PROVIDER_ADD_SAFE_KEYS:
        return match.group(0)
    if key == "secret_ref" and _SAFE_SECRET_REF.fullmatch(value):
        return match.group(0)
    return f"{match.group(1)}=***"


def redact_chat_credentials(text: str | None) -> str | None:
    """Redact credential-shaped values before chat text is persisted or logged."""
    if not text:
        return text
    cleaned = _KEY_SHAPED.sub("***", text)
    cleaned = _BEARER_HEADER.sub(r"\1 ***", cleaned)
    cleaned = _CREDENTIAL_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2)}***", cleaned)
    provider = _PROVIDER_ADD_SUFFIX.search(cleaned)
    if provider is not None:
        head = cleaned[: provider.start(2)]
        tail = _PROVIDER_TOKEN.sub(_redact_provider_token, provider.group(2))
        cleaned = head + tail
    return cleaned


def redact_payload(value: object) -> object:
    """Recursively redact credential-shaped strings in stored channel payloads."""
    if isinstance(value, str):
        return redact_chat_credentials(value)
    if isinstance(value, dict):
        return {key: redact_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    return value
