"""Offline, side-effect-free parsing of owner capability administration requests.

This module only returns typed intent data. It never contacts a registry, reads a
secret, performs an operation, or treats chat text as a credential source.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

from apps import clarifications

Operation = Literal["add", "test", "activate", "disable", "revoke", "list"]
CapabilityKind = Literal["provider", "integration"]

OPERATION_DESCRIPTIONS: Mapping[Operation, str] = MappingProxyType(
    {
        "add": "Prepare an inactive capability configuration; do not save or enable it.",
        "test": "Request a bounded validation test for the named capability.",
        "activate": "Request activation of the exact named capability; owner approval is required.",
        "disable": "Request disabling the named capability.",
        "revoke": "Request revocation of the named capability.",
        "list": "List configured capabilities without exposing secret values.",
    }
)

SAFE_ONBOARDING_INSTRUCTION = (
    "Do not send credentials in chat. If authentication is required, first store the "
    "secret in the vault through the trusted owner-only path; then provide only its "
    "secret_ref."
)

_OPERATION_PHRASES: Mapping[Operation, tuple[str, ...]] = {
    "add": (
        "add",
        "create",
        "register",
        "যোগ করো",
        "যোগ করুন",
        "তৈরি করো",
        "তৈরি করুন",
        "নতুন করে",
        "add koro",
        "add korun",
        "set up",
        "setup",
    ),
    "test": (
        "test",
        "validate",
        "check",
        "পরীক্ষা করো",
        "পরীক্ষা করুন",
        "টেস্ট করো",
        "test koro",
        "check koro",
    ),
    "activate": (
        "activate",
        "enable",
        "turn on",
        "চালু করো",
        "সক্রিয় করো",
        "সক্রিয় করো",
        "সক্রিয় করুন",
        "চালু koro",
        "enable koro",
    ),
    "disable": (
        "disable",
        "deactivate",
        "turn off",
        "বন্ধ করো",
        "নিষ্ক্রিয় করো",
        "নিষ্ক্রিয় করো",
        "বন্ধ koro",
        "disable koro",
    ),
    "revoke": (
        "revoke",
        "remove",
        "delete",
        "প্রত্যাহার করো",
        "সরিয়ে দাও",
        "সরিয়ে দাও",
        "মুছে ফেলো",
        "revoke koro",
        "remove koro",
    ),
    "list": (
        "list",
        "show",
        "display",
        "দেখাও",
        "দেখান",
        "তালিকা",
        "লিস্ট",
        "কী কী আছে",
        "কি কি আছে",
        "কোনগুলো আছে",
        "list koro",
    ),
}
_PROVIDER_PHRASES = (
    "provider",
    "providers",
    "model provider",
    "প্রোভাইডার",
    "প্রভাইডার",
    "প্রোভাইডারটি",
    "প্রোভাইডারগুলো",
    "মডেল প্রোভাইডার",
    "provider ta",
    "provider টি",
)
_INTEGRATION_PHRASES = (
    "integration",
    "integrations",
    "ইন্টিগ্রেশন",
    "ইন্টিগ্রেশনটা",
    "ইন্টিগ্রেশনগুলোর",
    "ইন্টিগ্রেশনগুলো",
    "integration ta",
    "ইন্টিগ্রেশন টি",
)
_NAME_MARKERS = ("named", "called", "নামের", "নাম", "যার নাম", "নাম হলো")
_SAFE_NAME_RE = re.compile(r"^[\w][\w .:/-]{0,99}$", re.UNICODE)
_SECRET_REF_RE = re.compile(r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")

_METADATA_PATTERNS: Mapping[str, tuple[str, ...]] = {
    "name": ("name", "নাম"),
    "provider_type": ("provider type", "provider_type", "ধরন", "টাইপ"),
    "base_url": ("base url", "base_url", "endpoint", "url", "বেস ইউআরএল", "এন্ডপয়েন্ট"),
    "model": ("model", "মডেল"),
    "auth_method": ("auth method", "auth_method", "authentication", "অথেনটিকেশন"),
    "secret_ref": ("secret_ref", "secret ref", "vault ref", "সিক্রেট রেফ"),
    "operation": ("operation", "operations", "অপারেশন"),
}


@dataclass(frozen=True, slots=True)
class CapabilityAdminIntent:
    """Immutable, credential-safe description of one parsed admin request."""

    operation: Operation | None
    capability_kind: CapabilityKind | None
    target_name: str | None
    metadata: tuple[tuple[str, str], ...]
    missing_fields: tuple[str, ...]
    questions: tuple[str, ...]
    operation_description: str
    requires_exact_scoped_approval: bool
    onboarding_instruction: str | None


def _matches(text: str, phrases: tuple[str, ...]) -> bool:
    return clarifications.contains_any(text, phrases)


def _detected_operations(text: str) -> tuple[Operation, ...]:
    return tuple(
        operation for operation, phrases in _OPERATION_PHRASES.items() if _matches(text, phrases)
    )


def _extract_named_target(text: str) -> str | None:
    for marker in _NAME_MARKERS:
        if not clarifications.contains_phrase(text, marker):
            continue
        match = re.search(
            rf"(?<![\w\u0980-\u09FF]){re.escape(marker)}\s+([\w][\w .:/-]{{0,99}})",
            text,
            flags=re.IGNORECASE | re.UNICODE,
        )
        if match is None:
            continue
        candidate = match.group(1).strip(" .,:;!?।")
        candidate = re.split(
            r"\s+(?:with|using|and|যার|এবং|সাথে|নিয়ে|niye)\b",
            candidate,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
        if _SAFE_NAME_RE.fullmatch(candidate) and not _looks_like_credential(candidate):
            return candidate
    return None


def _extract_metadata(text: str) -> tuple[tuple[str, str], ...]:
    """Extract only explicitly labeled, allowlisted non-secret metadata."""
    result: dict[str, str] = {}
    for field, markers in _METADATA_PATTERNS.items():
        for marker in markers:
            pattern = (
                rf"(?<![\w\u0980-\u09FF]){re.escape(marker)}\s*(?:is|:|=|হলো|হল)?\s*([^,;\n]+)"
            )
            match = re.search(pattern, text, flags=re.IGNORECASE | re.UNICODE)
            if match is None:
                continue
            value = match.group(1).strip().strip("'\"` ").rstrip(".?!")
            value = re.split(
                r"\s+(?:,|and|with|using|api[_-]?key|access[_-]?token|password|secret|"
                r"এবং|সাথে|নিয়ে|niye)\b",
                value,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip(" ,;:")
            # Never place a credential-like value in the result. A secret_ref is
            # accepted only as a recognized vault reference, not arbitrary text.
            if field == "secret_ref":
                if _SECRET_REF_RE.fullmatch(value):
                    result[field] = value
                break
            if field == "base_url":
                parts = urlsplit(value)
                if (
                    parts.scheme in {"http", "https"}
                    and parts.hostname
                    and parts.username is None
                    and parts.password is None
                    and not parts.query
                    and not parts.fragment
                    and not _looks_like_credential(value)
                ):
                    result[field] = value[:200]
                break
            if field in {"model", "provider_type", "auth_method", "operation", "name"}:
                if not _looks_like_credential(value):
                    result[field] = value[:200]
                break
    return tuple(sorted(result.items()))


def _contains_raw_credential(text: str) -> bool:
    labeled = re.search(
        r"(?i)(?:\b(?:api[\s_-]?key|access[\s_-]?token|password|credential|secret|token)\b\s*[:=]|"
        r"\bbearer\s+[A-Za-z0-9._~+/-]+=*)",
        text,
    )
    invalid_secret_ref = False
    for match in re.finditer(r"(?i)\bsecret[_ ]ref\s*[:=]\s*([^\s,;]+)", text):
        candidate = match.group(1).strip("'\"`")
        if not _SECRET_REF_RE.fullmatch(candidate):
            invalid_secret_ref = True
            break
    token_like = re.search(
        r"(?i)\b(?:sk-|pk-|key-|token-|ghp_|gho_|xox[baprs]-)[A-Za-z0-9._~+/-]{16,}"
        r"|\b[A-Za-z0-9_-]{40,}\b",
        text,
    )
    return labeled is not None or invalid_secret_ref or token_like is not None


def _looks_like_credential(value: str) -> bool:
    lowered = value.casefold()
    if any(
        marker in lowered
        for marker in (
            "api_key",
            "api-key",
            "api key",
            "access_token",
            "access token",
            "password",
            "bearer ",
        )
    ):
        return True
    # Avoid returning unlabeled high-entropy credential-looking strings.
    compact = value.strip()
    return len(compact) >= 24 and re.fullmatch(r"[A-Za-z0-9_./+=-]+", compact) is not None


def parse_capability_admin_intent(text: str) -> CapabilityAdminIntent | None:
    """Parse a clear provider/integration request, otherwise preserve normal chat.

    The parser is intentionally conservative: ambiguous commands return a
    clarification intent, while messages lacking both an admin verb and a
    capability target return ``None`` for ordinary chat passthrough.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()
    operations = _detected_operations(lowered)
    has_raw_credential = _contains_raw_credential(cleaned)
    has_provider = _matches(lowered, _PROVIDER_PHRASES)
    has_integration = _matches(lowered, _INTEGRATION_PHRASES)
    if not operations or not (has_provider or has_integration):
        return None

    questions: list[str] = []
    if len(operations) > 1:
        questions.append(
            "Which single operation do you want: add, test, activate, disable, revoke, or list?"
        )
    if has_raw_credential:
        questions.append(
            "Credentials are not accepted in chat. Remove the value and use only an existing vault secret_ref."
        )
    if has_provider and has_integration:
        questions.append("Do you mean a provider or an integration?")
    elif not (has_provider or has_integration):
        questions.append("Is this for a provider or an integration?")

    operation = operations[0] if len(operations) == 1 else None
    kind: CapabilityKind | None = None
    if has_provider != has_integration:
        kind = "provider" if has_provider else "integration"

    name = _extract_named_target(cleaned) if not has_raw_credential else None
    extracted_metadata = (
        dict(_extract_metadata(cleaned)) if operation == "add" and not has_raw_credential else {}
    )
    if name is not None:
        extracted_metadata.setdefault("name", name)
    metadata = tuple(sorted(extracted_metadata.items()))
    metadata_fields = set(extracted_metadata)
    missing: list[str] = []
    if operation == "add" and kind is not None:
        required = (
            ("name", "provider_type", "base_url", "model")
            if kind == "provider"
            else ("name", "base_url", "operation")
        )
        missing.extend(field for field in required if field not in metadata_fields)
        if has_raw_credential:
            missing.append("secret_ref")
        if "auth_method" in metadata_fields:
            auth_method = dict(metadata).get("auth_method", "").casefold()
            if auth_method not in {"none", "no auth", "নেই", "কোনোটি নয়"}:
                if auth_method in {"secret_ref", "secret ref", "vault", "vault ref"}:
                    if "secret_ref" not in metadata_fields:
                        missing.append("secret_ref")
                else:
                    missing.append("auth_method (choose none or secret_ref)")
        else:
            missing.append("auth_method (choose none or secret_ref)")
        questions.append(SAFE_ONBOARDING_INSTRUCTION)
    elif operation in {"test", "activate", "disable", "revoke"} and name is None:
        questions.append(
            "Which capability should I target? Provide its exact registered name or ID."
        )

    if operation == "activate":
        questions.append(
            "Activation requires exact scoped owner approval for the current configuration; "
            "this parser does not approve or activate anything."
        )

    return CapabilityAdminIntent(
        operation=operation,
        capability_kind=kind,
        target_name=name,
        metadata=metadata,
        missing_fields=tuple(dict.fromkeys(missing)),
        questions=tuple(questions),
        operation_description=(
            OPERATION_DESCRIPTIONS[operation]
            if operation is not None
            else "Clarify which single capability administration operation is intended."
        ),
        requires_exact_scoped_approval=operation == "activate",
        onboarding_instruction=SAFE_ONBOARDING_INSTRUCTION if operation == "add" else None,
    )


__all__ = [
    "OPERATION_DESCRIPTIONS",
    "SAFE_ONBOARDING_INSTRUCTION",
    "CapabilityAdminIntent",
    "CapabilityKind",
    "Operation",
    "parse_capability_admin_intent",
]
