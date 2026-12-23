"""Tests for the truthful capability context (no network, no DB, no side effects)."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

import pytest

from apps.browser_contract import BROWSER_DRIVER_AVAILABLE
from apps.capability_context import (
    CAPABILITY_CONTEXT_HEADER,
    CAPABILITY_CONTEXT_HEADER_BN,
    Capability,
    build_capability_context,
    normalize_language,
    render_capability_context,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

AVAILABLE_NAMES = {
    "chat",
    "calculator",
    "memory",
    "web_search",
    "hermes_file",
    "hermes_terminal",
    "hermes_research",
    "hermes_pdf",
    "hermes_xlsx",
    "hermes_document_delivery",
    "scheduling",
}
UNAVAILABLE_NAMES = {
    "hermes_browser",
    "browser_automation",
    "provider_administration",
    "integration_administration",
    "external_account_creation",
    "unapproved_deployment",
}

FORBIDDEN_CREATE_FILES_PHRASES = (
    # English generic refusals.
    "cannot create files",
    "can't create files",
    "can not create files",
    "unable to create files",
    "not able to create files",
    "cannot create file",
    "can't create file",
    "cannot make files",
    "can't make files",
    "can not make files",
    "cannot create any files",
    # Bengali generic refusals.
    "ফাইল তৈরি করতে পারি না",
    "ফাইল তৈরি করতে পারবে না",
    "ফাইল বানাতে পারি না",
    "ফাইল বানাতে পারবে না",
    "ফাইল তৈরি করা যায় না",
    "ফাইল তৈরি সম্ভব নয়",
    "ফাইল তৈরি করতে অক্ষম",
)


def _by_name() -> dict[str, Capability]:
    return {item.name: item for item in build_capability_context()}


# ---------------------------------------------------------------------------
# capability data
# ---------------------------------------------------------------------------


def test_capability_dataclass_has_required_fields() -> None:
    assert [field.name for field in fields(Capability)] == [
        "name",
        "available",
        "evidence",
        "limitation",
    ]


def test_build_capability_context_returns_exact_truthful_set() -> None:
    capabilities = build_capability_context()
    assert isinstance(capabilities, tuple)
    names = [item.name for item in capabilities]
    assert len(names) == len(set(names)), "capability names must be unique"
    assert set(names) == AVAILABLE_NAMES | UNAVAILABLE_NAMES

    indexed = _by_name()
    for name in AVAILABLE_NAMES:
        item = indexed[name]
        assert item.available is True, f"{name} must be reported available"
        assert item.evidence.strip(), f"{name} needs evidence"
        assert item.limitation.strip(), f"{name} needs a truthful limitation"

    for name in UNAVAILABLE_NAMES:
        item = indexed[name]
        assert item.available is False, f"{name} must be reported unavailable"
        assert item.evidence.strip(), f"{name} needs evidence"
        assert item.limitation.strip(), f"{name} needs a truthful limitation"


def test_hermes_file_research_and_document_capabilities_are_available() -> None:
    indexed = _by_name()
    for name in (
        "hermes_file",
        "hermes_terminal",
        "hermes_research",
        "hermes_pdf",
        "hermes_xlsx",
        "hermes_document_delivery",
    ):
        assert indexed[name].available is True


def test_browser_and_external_effects_are_explicitly_unavailable() -> None:
    indexed = _by_name()
    assert indexed["hermes_browser"].available is False
    assert indexed["browser_automation"].available is False
    assert indexed["external_account_creation"].available is False
    assert indexed["unapproved_deployment"].available is False
    assert BROWSER_DRIVER_AVAILABLE is False
    assert "browser_contract.py" in indexed["browser_automation"].evidence
    assert "browser_runtime.py" in indexed["browser_automation"].evidence
    assert "historical worker smoke only" in indexed["hermes_browser"].evidence
    assert "CAPTCHA" in indexed["hermes_browser"].limitation
    assert "unwired" in indexed["hermes_browser"].limitation


def test_capability_evidence_points_at_real_sources() -> None:
    indexed = _by_name()
    expected_paths = {
        "chat": "apps/hermes_integration.py",
        "calculator": "core/tools/builtin.py",
        "memory": "apps/memory.py",
        "web_search": "core/tools/builtin.py",
        "hermes_file": "deploy/phase05-acceptance/run_acceptance.py",
        "hermes_terminal": "deploy/phase05-acceptance/run_acceptance.py",
        "hermes_research": "deploy/phase05-acceptance/run_acceptance.py",
        "hermes_browser": "apps/browser_runtime.py",
        "hermes_pdf": "deploy/phase05-acceptance/run_acceptance.py",
        "hermes_xlsx": "deploy/phase05-acceptance/run_acceptance.py",
        "hermes_document_delivery": "apps/agent_tasks.py",
        "scheduling": "apps/scheduler_lite.py",
        "browser_automation": "apps/browser_runtime.py",
        "external_account_creation": "apps/browser_contract.py",
        "unapproved_deployment": "apps/website_publishing.py",
    }
    for name, relative_path in expected_paths.items():
        assert relative_path in indexed[name].evidence
        assert (REPO_ROOT / relative_path).is_file(), f"missing evidence file: {relative_path}"


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def test_render_english_lists_available_and_unavailable_truthfully() -> None:
    rendered = render_capability_context("en")
    assert rendered.startswith(CAPABILITY_CONTEXT_HEADER)
    assert "Available now:" in rendered
    assert "Unavailable (do not claim these):" in rendered

    lines = rendered.splitlines()
    for name in AVAILABLE_NAMES:
        matching = [line for line in lines if line.startswith(f"- {name}:")]
        assert matching, f"missing available line for {name}"
        assert "unavailable" not in matching[0].casefold()

    for name in UNAVAILABLE_NAMES:
        matching = [line for line in lines if line.startswith(f"- {name}:")]
        assert matching, f"missing unavailable line for {name}"
        assert "unavailable" in matching[0].casefold()

    file_line = next(line for line in lines if line.startswith("- hermes_file:"))
    assert "create, edit and verify files" in file_line


def test_render_bengali_lists_available_and_unavailable_truthfully() -> None:
    rendered = render_capability_context()
    assert rendered.startswith(CAPABILITY_CONTEXT_HEADER_BN)
    assert "এখন উপলব্ধ:" in rendered
    assert "উপলব্ধ নয় (এগুলো দাবি করা যাবে না):" in rendered

    lines = rendered.splitlines()
    for name in AVAILABLE_NAMES:
        matching = [line for line in lines if line.startswith(f"- {name}:")]
        assert matching, f"missing available line for {name}"
        assert "উপলব্ধ নয়" not in matching[0]

    for name in UNAVAILABLE_NAMES:
        matching = [line for line in lines if line.startswith(f"- {name}:")]
        assert matching, f"missing unavailable line for {name}"
        assert "উপলব্ধ নয়" in matching[0]


@pytest.mark.parametrize("language", ["bn", "en", "bn-BD", "en-US", "English", "bangla"])
def test_render_never_contains_generic_cannot_create_files_text(language: str) -> None:
    rendered = render_capability_context(language)
    lowered = rendered.casefold()
    for phrase in FORBIDDEN_CREATE_FILES_PHRASES:
        assert phrase.casefold() not in lowered, f"forbidden phrase in {language}: {phrase}"


@pytest.mark.parametrize("language", ["bn", "en"])
def test_render_never_claims_browser_automation_exists(language: str) -> None:
    rendered = render_capability_context(language)
    lines = rendered.splitlines()
    browser_lines = [line for line in lines if "browser_automation" in line]
    assert len(browser_lines) == 1
    marker = "উপলব্ধ নয়" if normalize_language(language) == "bn" else "unavailable"
    assert marker in browser_lines[0].casefold()

    lowered = rendered.casefold()
    false_claims = (
        "browser automation is available",
        "browser automation is supported",
        "can automate the browser",
        "can control a browser",
        "ব্রাউজার অটোমেশন আছে",
        "ব্রাউজার নিয়ন্ত্রণ করতে পারি",
        "ব্রাউজার ব্যবহার করতে পারি",
    )
    for claim in false_claims:
        assert claim.casefold() not in lowered


def test_browser_unavailability_is_reported_on_its_own_capability() -> None:
    browser = _by_name()["browser_automation"]
    assert browser.available is False
    assert "dry-run" in browser.limitation
    assert "forbidden" in browser.limitation


def test_render_is_deterministic_and_has_no_owner_specific_content() -> None:
    first = render_capability_context("bn")
    second = render_capability_context("bn")
    assert first == second
    source = (REPO_ROOT / "apps" / "capability_context.py").read_text(encoding="utf-8")
    for marker in ("Jahid", "জাহিদ", "university report", "Amazon", "Germany"):
        assert marker not in source
        assert marker not in first


# ---------------------------------------------------------------------------
# language handling and custom capability lists
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en", "en"),
        ("EN", "en"),
        ("en-US", "en"),
        ("en_US", "en"),
        ("english", "en"),
        ("bn", "bn"),
        ("bn-BD", "bn"),
        ("bangla", "bn"),
        ("বাংলা", "bn"),
        ("", "bn"),
        (None, "bn"),
        ("fr", "bn"),
    ],
)
def test_normalize_language(value: object, expected: str) -> None:
    assert normalize_language(value) == expected


def test_render_accepts_custom_capability_sequence() -> None:
    custom = (
        Capability(name="custom_tool", available=True, evidence="e", limitation="only local"),
        Capability(
            name="browser_automation",
            available=False,
            evidence="e",
            limitation="no driver",
        ),
    )
    rendered = render_capability_context("en", capabilities=custom)
    assert "- custom_tool: only local" in rendered
    assert "- browser_automation: unavailable" in rendered
    assert "hermes_file" not in rendered


def test_render_handles_all_available_or_all_unavailable_sets() -> None:
    available_only = (Capability(name="chat", available=True, evidence="e"),)
    rendered = render_capability_context("en", capabilities=available_only)
    unavailable_section = rendered.split("Unavailable (do not claim these):", 1)[1]
    assert "- none" in unavailable_section

    unavailable_only = (Capability(name="browser_automation", available=False, evidence="e"),)
    rendered = render_capability_context("en", capabilities=unavailable_only)
    available_section = rendered.split("Available now:", 1)[1].split(
        "Unavailable (do not claim these):", 1
    )[0]
    assert "- none" in available_section
