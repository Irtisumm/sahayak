"""Tests for the contained browser-action contract (no driver, no network)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

import apps.browser_contract as browser_contract
from apps.browser_contract import (
    BROWSER_DRIVER_AVAILABLE,
    ApprovalRequired,
    BrowserAction,
    BrowserRequest,
    InvalidBrowserURLError,
    prepare_action,
    requires_approval,
    validate_browser_url,
)

# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "https://example.com/path?q=1#frag",
        "http://example.com:8080/ok",
        "https://sub.example.co.uk/products",
        "https://93.184.216.34/page",
        "https://[2606:4700:4700::1111]/",
    ],
)
def test_validate_browser_url_accepts_public_http_urls(url: str) -> None:
    assert validate_browser_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "/relative/path",
        "file:///etc/passwd",
        "data:text/html,<script>alert(1)</script>",
        "javascript:alert(1)",
        "vbscript:msgbox(1)",
        "ftp://example.com/file",
        "ws://example.com/socket",
        "http://user:pass@example.com/",
        "http://user@example.com/",
        "https://example.com@evil.example/",
        "http://localhost/",
        "http://LOCALHOST:3000/",
        "http://localhost./",
        "http://app.localhost/",
        "http://printer.local/",
        "http://metadata.google.internal/",
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/admin",
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://127.1/",
        "http://intranet/",
        "http://example.com\\@evil.example/",
        "http://example.com/path with space",
        "http://example.com/\nnext",
        "http:///nohost",
        "http://example.com:notaport/",
    ],
)
def test_validate_browser_url_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises((InvalidBrowserURLError, ValueError)):
        validate_browser_url(url)


def test_validate_browser_url_rejects_non_string() -> None:
    with pytest.raises(InvalidBrowserURLError):
        validate_browser_url(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Approval gating
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "action",
    [
        BrowserAction.NAVIGATE,
        BrowserAction.SNAPSHOT,
        BrowserAction.EXTRACT,
        BrowserAction.FILL,
        "navigate",
        "snapshot",
        "extract",
        "fill",
    ],
)
def test_read_only_actions_do_not_require_approval(action) -> None:
    assert requires_approval(action) is False


@pytest.mark.parametrize(
    "action",
    [
        BrowserAction.SUBMIT,
        "submit",
        "account_creation",
        "publication",
        "publish",
        "purchase",
        "send_message",
        "external_effect",
    ],
)
def test_external_effect_actions_require_approval(action) -> None:
    assert requires_approval(action) is True


def test_unknown_action_is_rejected() -> None:
    with pytest.raises(ValueError):
        requires_approval("teleport")
    with pytest.raises(ValueError):
        BrowserRequest(action="teleport")


def test_submit_without_approval_raises_and_never_executes() -> None:
    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com", "message": "hello"},
    )
    with pytest.raises(ApprovalRequired) as excinfo:
        prepare_action(request)
    assert excinfo.value.action == "submit"
    assert excinfo.value.url == "https://example.com/contact"


def test_submit_with_approval_returns_dry_run_preview_not_execution() -> None:
    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com"},
        approval_id="approval-123",
    )
    result = prepare_action(request, approved=True)
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["requires_approval"] is True
    assert result["approved"] is True
    assert result["approval_id"] == "approval-123"
    assert result["side_effects"] == ["form_submission"]
    assert result["driver_available"] is False
    assert result["preview"]["submitted"] is False
    assert "after owner approval" in result["preview"]["description"]


def test_read_only_action_works_without_approval() -> None:
    result = prepare_action(
        BrowserRequest(action="navigate", url="https://example.com")
    )
    assert result["requires_approval"] is False
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["url"] == "https://example.com"


def test_navigate_requires_url() -> None:
    with pytest.raises(ValueError):
        prepare_action(BrowserRequest(action=BrowserAction.NAVIGATE))


def test_prepare_action_validates_url_before_anything_else() -> None:
    with pytest.raises(InvalidBrowserURLError):
        prepare_action(
            BrowserRequest(action=BrowserAction.NAVIGATE, url="http://127.0.0.1/")
        )
    with pytest.raises(InvalidBrowserURLError):
        prepare_action(
            BrowserRequest(
                action=BrowserAction.SUBMIT,
                url="file:///etc/passwd",
            ),
            approved=True,
        )


# ---------------------------------------------------------------------------
# Dry-run form fill
# ---------------------------------------------------------------------------

def test_dry_run_form_fill_previews_fields_and_redacts_secrets() -> None:
    request = BrowserRequest(
        action=BrowserAction.FILL,
        url="https://example.com/apply",
        fields={
            "name": "Jahid",
            "email": "owner@example.com",
            "password": "super-secret",
            "api_token": "tok-123",
        },
    )
    result = prepare_action(request)
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["requires_approval"] is False
    assert result["side_effects"] == []
    fields = result["preview"]["fields"]
    assert fields["name"] == "Jahid"
    assert fields["email"] == "owner@example.com"
    assert fields["password"] == "***REDACTED***"
    assert fields["api_token"] == "***REDACTED***"
    assert set(result["preview"]["redacted_fields"]) == {"password", "api_token"}
    assert result["preview"]["submitted"] is False
    # Raw secret must not leak into the serialized preview.
    assert "super-secret" not in repr(result)
    assert "tok-123" not in repr(result)


def test_dry_run_form_fill_supports_ref_and_text() -> None:
    request = BrowserRequest(
        action="fill",
        url="https://example.com/form",
        ref="input[name=email]",
        text="owner@example.com",
    )
    result = prepare_action(request)
    assert result["preview"]["fields"] == {"input[name=email]": "owner@example.com"}
    assert result["executed"] is False


# ---------------------------------------------------------------------------
# No false browser claim
# ---------------------------------------------------------------------------

def test_module_has_no_real_browser_driver_or_network() -> None:
    assert BROWSER_DRIVER_AVAILABLE is False
    source_path = Path(inspect.getfile(browser_contract))
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {
        "playwright",
        "selenium",
        "pyppeteer",
        "requests",
        "httpx",
        "urllib3",
        "socket",
        "subprocess",
        "webbrowser",
    }
    assert imported.isdisjoint(forbidden), imported & forbidden


@pytest.mark.parametrize(
    "request_obj",
    [
        BrowserRequest(action=BrowserAction.NAVIGATE, url="https://example.com"),
        BrowserRequest(action=BrowserAction.SNAPSHOT, url="https://example.com"),
        BrowserRequest(
            action=BrowserAction.EXTRACT,
            url="https://example.com",
            instruction="list product prices",
        ),
        BrowserRequest(
            action=BrowserAction.FILL,
            url="https://example.com",
            fields={"q": "shoes"},
        ),
        BrowserRequest(
            action=BrowserAction.SUBMIT,
            url="https://example.com",
            fields={"q": "shoes"},
        ),
    ],
)
def test_every_action_reports_dry_run_and_no_execution(request_obj) -> None:
    approved = request_obj.action is BrowserAction.SUBMIT
    result = prepare_action(request_obj, approved=approved)
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["driver_available"] is False
    assert result["driver"] is None
    assert "nothing was navigated" in result["note"]
    assert result["preview"]["description"].startswith("Would ")
