from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from apps.capability_admin_intents import (
    OPERATION_DESCRIPTIONS,
    SAFE_ONBOARDING_INSTRUCTION,
    parse_capability_admin_intent,
)


@pytest.fixture(autouse=True)
def _shared_db() -> None:
    """Parser tests are offline and do not need the project-wide database fixture."""


@pytest.fixture(autouse=True)
def _clean() -> None:
    """Override project database cleanup; this module exercises no persistence."""


@pytest.mark.parametrize(
    ("text", "operation", "kind"),
    [
        ("add provider named Northstar", "add", "provider"),
        ("provider ta test koro", "test", "provider"),
        ("activate integration named inventory", "activate", "integration"),
        ("ইন্টিগ্রেশনটা বন্ধ করো", "disable", "integration"),
        ("প্রোভাইডার প্রত্যাহার করো", "revoke", "provider"),
        ("ইন্টিগ্রেশনগুলোর তালিকা দেখাও", "list", "integration"),
        ("provider যোগ করুন", "add", "provider"),
        ("integration ta test koro", "test", "integration"),
        ("provider সক্রিয় করো", "activate", "provider"),
        ("integration disable koro", "disable", "integration"),
        ("provider remove koro", "revoke", "provider"),
        ("providers list koro", "list", "provider"),
        ("list providers", "list", "provider"),
        ("integration list koro", "list", "integration"),
    ],
)
def test_language_variants_resolve_typed_intents(text: str, operation: str, kind: str) -> None:
    intent = parse_capability_admin_intent(text)
    assert intent is not None
    assert intent.operation == operation
    assert intent.capability_kind == kind


def test_add_returns_missing_fields_and_safe_onboarding_instruction() -> None:
    intent = parse_capability_admin_intent("add provider named Northstar")
    assert intent is not None
    assert intent.missing_fields == (
        "provider_type",
        "base_url",
        "model",
        "auth_method (choose none or secret_ref)",
    )
    assert "name" not in intent.missing_fields
    assert intent.onboarding_instruction == SAFE_ONBOARDING_INSTRUCTION
    assert "trusted owner-only path" in intent.onboarding_instruction


def test_add_accepts_only_secret_reference_not_credential_value() -> None:
    raw_credential = "sk-live-abc123xyz"
    intent = parse_capability_admin_intent(
        "add provider named Northstar, base_url=https://api.example.com, "
        "model=chat-v1, provider type=custom, auth_method=secret_ref, "
        f"api_key={raw_credential}"
    )
    assert intent is not None
    rendered = repr(intent)
    assert raw_credential not in rendered
    assert "api_key" not in dict(intent.metadata)
    assert "secret_ref" in intent.missing_fields
    assert any("Credentials are not accepted" in question for question in intent.questions)
    assert intent.target_name is None
    assert intent.metadata == ()

    safe_ref = parse_capability_admin_intent(
        "add provider named Northstar, base_url=https://api.example.com, "
        "model=chat-v1, provider type=custom, auth_method=secret_ref, "
        "secret_ref=vault://owner/provider-key"
    )
    assert safe_ref is not None
    assert dict(safe_ref.metadata).get("secret_ref") == "vault://owner/provider-key"


def test_ambiguous_operation_and_scope_are_reported_as_questions() -> None:
    intent = parse_capability_admin_intent("add and activate provider")
    assert intent is not None
    assert any("Which single operation" in question for question in intent.questions)
    assert intent.operation is None
    assert intent.requires_exact_scoped_approval is False
    assert not any("owner approval" in question for question in intent.questions)

    both_kinds = parse_capability_admin_intent("list providers and integrations")
    assert both_kinds is not None
    assert both_kinds.capability_kind is None
    assert any("provider or an integration" in question for question in both_kinds.questions)


def test_activation_requires_exact_scoped_approval_and_has_no_side_effect_signal() -> None:
    intent = parse_capability_admin_intent("activate provider named Northstar")
    assert intent is not None
    assert intent.requires_exact_scoped_approval is True
    assert any("exact scoped owner approval" in question for question in intent.questions)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("add provider named Northstar api_key=sentinel-secret-value", "secret_ref"),
        ("add integration secret: abcdefghijklmnopqrstuvwxyz012345", "secret_ref"),
        ("add provider named Northstar Bearer token-value", "secret_ref"),
    ],
)
def test_raw_credential_values_are_never_returned(text: str, expected: str) -> None:
    intent = parse_capability_admin_intent(text)
    assert intent is not None
    assert "sentinel-secret-value" not in repr(intent)
    assert "abcdefghijklmnopqrstuvwxyz012345" not in repr(intent)
    assert intent.metadata == ()
    assert expected in intent.missing_fields
    assert any("Credentials are not accepted" in question for question in intent.questions)


def test_ordinary_chat_is_passthrough() -> None:
    assert parse_capability_admin_intent("Hi, how are you? I like this provider.") is None
    assert parse_capability_admin_intent("Can you explain how integrations work?") is None
    assert parse_capability_admin_intent("") is None


def test_operation_descriptions_are_immutable() -> None:
    with pytest.raises(TypeError):
        OPERATION_DESCRIPTIONS["activate"] = "activate without approval"  # type: ignore[index]

    intent = parse_capability_admin_intent("list providers")
    assert intent is not None
    with pytest.raises(FrozenInstanceError):
        intent.operation = "revoke"  # type: ignore[misc]
