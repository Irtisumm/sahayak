"""Tests for the contained browser-session contract.

Every test uses an in-memory fake runtime: no browser is launched, no network
connection is opened and no driver package is installed or imported.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import socket
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import apps.browser_runtime as browser_runtime
import apps.browser_session as browser_session
from apps.browser_contract import (
    ApprovalRequired,
    BrowserAction,
    BrowserRequest,
    InvalidBrowserURLError,
)
from apps.browser_runtime import (
    BROWSER_ENABLED_ENV,
    BROWSER_RUNTIME_ENV,
    BrowserPage,
    BrowserRuntimeNotStarted,
    BrowserRuntimeStatus,
    BrowserUnavailable,
    UnavailableBrowserRuntime,
    validate_runtime_protocol,
)
from apps.browser_session import (
    SCREENSHOT_SCHEMA,
    ApprovalRecord,
    BrowserSession,
    BrowserSessionManager,
    Screenshot,
    SessionOwnerError,
    create_session,
)

OWNER = "owner-1"
OTHER_OWNER = "owner-2"
SUBMIT_URL = "https://example.com/contact"


def _png_bytes(width: int = 640, height: int = 480) -> bytes:
    ihdr_payload = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    chunk = (
        (13).to_bytes(4, "big")
        + b"IHDR"
        + ihdr_payload
        + b"\x00\x00\x00\x00"
    )
    return b"\x89PNG\r\n\x1a\n" + chunk + b"fake-png-body"


class FakeRuntime:
    """In-memory BrowserRuntime adapter; records every call."""

    def __init__(
        self,
        status: BrowserRuntimeStatus = BrowserRuntimeStatus.BROWSER_USE,
        *,
        screenshot_bytes: bytes | None = None,
    ) -> None:
        self._status = status
        self.calls: list[tuple[Any, ...]] = []
        self.start_error: Exception | None = None
        self.stop_error: Exception | None = None
        self.screenshot_bytes = (
            _png_bytes() if screenshot_bytes is None else screenshot_bytes
        )
        self.snapshot_text = "<html><body>Example</body></html>"
        self.extract_result: Any = {"items": ["alpha", "beta"]}

    @property
    def status(self) -> BrowserRuntimeStatus:
        return self._status

    async def start(self) -> None:
        self.calls.append(("start",))
        if self.start_error is not None:
            raise self.start_error

    async def stop(self) -> None:
        self.calls.append(("stop",))
        if self.stop_error is not None:
            raise self.stop_error

    async def navigate(self, url: str) -> BrowserPage:
        self.calls.append(("navigate", url))
        return BrowserPage(url=url, title="Example Domain", status=200)

    async def snapshot(self) -> str:
        self.calls.append(("snapshot",))
        return self.snapshot_text

    async def click(self, ref: str) -> None:
        self.calls.append(("click", ref))

    async def fill(self, ref: str, text: str) -> None:
        self.calls.append(("fill", ref, text))

    async def extract(self, instruction: str) -> dict[str, Any]:
        self.calls.append(("extract", instruction))
        result: dict[str, Any] = self.extract_result
        return result

    async def screenshot(self) -> bytes:
        self.calls.append(("screenshot",))
        return self.screenshot_bytes

    async def submit(
        self,
        request: BrowserRequest,
        approved: bool | str = False,
    ) -> dict[str, Any]:
        self.calls.append(("submit", request.kind, approved))
        return {"ok": True, "executed": True, "approval_id": approved}

    async def execute_external(
        self,
        action: str,
        *,
        url: str | None = None,
        fields: dict[str, str] | None = None,
        approval: ApprovalRecord | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "execute_external",
                action,
                url,
                approval.approval_id if approval is not None else None,
            )
        )
        return {"ok": True, "action": action, "field_count": len(fields or {})}


def _submit_request(**overrides: Any) -> BrowserRequest:
    values: dict[str, Any] = {
        "action": BrowserAction.SUBMIT,
        "url": SUBMIT_URL,
        "fields": {
            "email": "owner@example.com",
            "message": "hello",
            "password": "raw-secret",
        },
    }
    values.update(overrides)
    return BrowserRequest(**values)


# ---------------------------------------------------------------------------
# Protocol and owner scoping
# ---------------------------------------------------------------------------


def test_session_satisfies_runtime_protocol_and_binds_owner() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER, session_id="session-1")
    # validate_runtime_protocol returns None on success and raises otherwise.
    validate_runtime_protocol(session)
    assert session.owner_id == OWNER
    assert session.session_id == "session-1"
    assert session.status is BrowserRuntimeStatus.BROWSER_USE
    assert session.available is True
    assert session.started is False
    session.ensure_owner(OWNER)
    with pytest.raises(SessionOwnerError):
        session.ensure_owner(OTHER_OWNER)
    with pytest.raises(ValueError):
        session.ensure_owner("  ")


def test_session_rejects_empty_owner_and_session_id() -> None:
    runtime = FakeRuntime()
    with pytest.raises(ValueError, match="owner_id"):
        BrowserSession(runtime, owner_id="")
    with pytest.raises(ValueError, match="owner_id"):
        BrowserSession(runtime, owner_id="   ")
    with pytest.raises(ValueError, match="session_id"):
        BrowserSession(runtime, owner_id=OWNER, session_id=" ")


# ---------------------------------------------------------------------------
# Navigation validation and lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "data:text/html,<script>alert(1)</script>",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
        "http://example.com\\@evil.example/",
        "http://example.com/path with space",
        "http:///nohost",
    ],
)
async def test_navigate_rejects_unsafe_url_before_driver(url: str) -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    with pytest.raises(InvalidBrowserURLError):
        await session.navigate(url)
    await session.start()
    with pytest.raises(InvalidBrowserURLError):
        await session.navigate(url)
    assert not any(call[0] == "navigate" for call in runtime.calls)


async def test_navigate_requires_start_and_passes_validated_url() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    with pytest.raises(BrowserRuntimeNotStarted):
        await session.navigate("https://example.com")
    assert runtime.calls == []

    await session.start()
    page = await session.navigate("https://example.com/products?q=1")
    assert page.url == "https://example.com/products?q=1"
    assert page.title == "Example Domain"
    assert ("navigate", "https://example.com/products?q=1") in runtime.calls
    assert session.current_url == "https://example.com/products?q=1"
    assert session.current_page is page


async def test_read_only_operations_delegate_and_validate() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()
    assert await session.snapshot() == runtime.snapshot_text
    assert await session.extract("list prices") == {"items": ["alpha", "beta"]}
    await session.click("#search")
    await session.fill("#email", "owner@example.com")
    assert ("snapshot",) in runtime.calls
    assert ("extract", "list prices") in runtime.calls
    assert ("click", "#search") in runtime.calls
    assert ("fill", "#email", "owner@example.com") in runtime.calls

    with pytest.raises(ValueError):
        await session.click(" ")
    with pytest.raises(ValueError):
        await session.fill("", "value")
    with pytest.raises(TypeError):
        await session.fill("#email", 123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await session.extract("")

    runtime.extract_result = "not-a-dict"
    with pytest.raises(TypeError, match="extract must return a dict"):
        await session.extract("anything")


# ---------------------------------------------------------------------------
# Screenshot bytes and metadata
# ---------------------------------------------------------------------------


async def test_screenshot_returns_bytes_and_metadata() -> None:
    png = _png_bytes(width=1280, height=720)
    runtime = FakeRuntime(screenshot_bytes=png)
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()
    await session.navigate("https://example.com/report")

    shot = await session.screenshot()
    assert isinstance(shot, Screenshot)
    assert shot.data == png
    assert shot.byte_length == len(png)
    assert shot.sha256 == hashlib.sha256(png).hexdigest()
    assert shot.mime_type == "image/png"
    assert shot.width == 1280
    assert shot.height == 720
    assert shot.size == (1280, 720)
    assert shot.url == "https://example.com/report"
    assert shot.title == "Example Domain"
    assert shot.captured_at.endswith("Z")
    datetime.fromisoformat(shot.captured_at.replace("Z", "+00:00"))
    assert ("screenshot",) in runtime.calls

    metadata = shot.metadata()
    assert metadata["schema"] == SCREENSHOT_SCHEMA
    assert "data" not in metadata
    assert metadata["sha256"] == shot.sha256
    assert metadata["byte_length"] == len(png)
    assert metadata["width"] == 1280
    assert metadata["height"] == 720
    assert shot.to_dict()["mime_type"] == "image/png"
    assert shot.to_dict(include_data=True)["data"] == png
    assert await session.screenshot_bytes() == png


async def test_screenshot_rejects_missing_or_invalid_bytes() -> None:
    runtime = FakeRuntime(screenshot_bytes=b"")
    session = BrowserSession(runtime, owner_id=OWNER)
    with pytest.raises(BrowserRuntimeNotStarted):
        await session.screenshot()
    await session.start()
    with pytest.raises(ValueError, match="no bytes"):
        await session.screenshot()

    runtime.screenshot_bytes = "not-bytes"  # type: ignore[assignment]
    with pytest.raises(TypeError, match="must return bytes"):
        await session.screenshot()


# ---------------------------------------------------------------------------
# Dry-run form fill
# ---------------------------------------------------------------------------


async def test_preview_fill_is_dry_run_and_redacts_secrets_without_driver() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    fields = {
        "name": "Jahid",
        "email": "owner@example.com",
        "password": "super-secret",
        "api_token": "tok-123",
    }
    preview = session.preview_fill(fields, url="https://example.com/apply")
    assert preview["schema"] == "sahayak.phase07.browser_action.v1"
    assert preview["dry_run"] is True
    assert preview["executed"] is False
    assert preview["requires_approval"] is False
    assert preview["preview"]["submitted"] is False
    assert preview["preview"]["fields"]["name"] == "Jahid"
    assert preview["preview"]["fields"]["password"] == "***REDACTED***"
    assert preview["preview"]["fields"]["api_token"] == "***REDACTED***"
    assert set(preview["preview"]["redacted_fields"]) == {"password", "api_token"}
    assert preview["owner_id"] == OWNER
    assert preview["session_id"] == session.session_id
    assert "super-secret" not in repr(preview)
    assert "tok-123" not in repr(preview)
    assert runtime.calls == []

    result = await session.fill_form(
        {"email": "owner@example.com", "password": "super-secret"},
        url="https://example.com/apply",
    )
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["preview"]["submitted"] is False
    assert result["preview"]["fields"]["password"] == "***REDACTED***"
    assert "super-secret" not in repr(result)
    assert runtime.calls == []


async def test_preview_fill_validates_url_and_field_types() -> None:
    session = BrowserSession(FakeRuntime(), owner_id=OWNER)
    with pytest.raises(InvalidBrowserURLError):
        session.preview_fill({"email": "x"}, url="http://127.0.0.1/")
    with pytest.raises(TypeError):
        session.preview_fill("not-a-mapping")  # type: ignore[arg-type]


async def test_fill_form_dry_run_false_fills_without_submitting() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    with pytest.raises(BrowserRuntimeNotStarted):
        await session.fill_form(
            {"email": "owner@example.com"},
            url="https://example.com/form",
            dry_run=False,
        )
    await session.start()
    result = await session.fill_form(
        {"email": "owner@example.com", "password": "super-secret"},
        url="https://example.com/form",
        dry_run=False,
    )
    assert result["dry_run"] is False
    assert result["executed"] is True
    assert result["submitted"] is False
    assert result["requires_approval"] is False
    assert result["fields"]["password"] == "***REDACTED***"
    assert "super-secret" not in repr(result)
    assert ("fill", "email", "owner@example.com") in runtime.calls
    assert ("fill", "password", "super-secret") in runtime.calls
    assert not any(call[0] in ("submit", "execute_external") for call in runtime.calls)


# ---------------------------------------------------------------------------
# Approval record gating
# ---------------------------------------------------------------------------


async def test_submit_without_approval_is_refused_before_driver() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()
    request = _submit_request()
    with pytest.raises(ApprovalRequired) as excinfo:
        await session.submit(request)
    assert excinfo.value.action == "submit"
    assert excinfo.value.url == SUBMIT_URL
    assert not any(call[0] == "submit" for call in runtime.calls)

    # Booleans and bare token strings are not approval records.
    with pytest.raises(TypeError, match="ApprovalRecord"):
        await session.submit(request, approval=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ApprovalRecord"):
        await session.submit(request, approval="approval-123")  # type: ignore[arg-type]

    wrong_owner = ApprovalRecord(
        approval_id="approval-1",
        owner_id=OTHER_OWNER,
        action="submit",
        url=SUBMIT_URL,
    )
    with pytest.raises(ApprovalRequired, match="owner"):
        await session.submit(request, approval=wrong_owner)

    wrong_action = ApprovalRecord(
        approval_id="approval-2",
        owner_id=OWNER,
        action="publication",
        url=SUBMIT_URL,
    )
    with pytest.raises(ApprovalRequired, match="does not match"):
        await session.submit(request, approval=wrong_action)

    wrong_url = ApprovalRecord(
        approval_id="approval-3",
        owner_id=OWNER,
        action="submit",
        url="https://example.com/other",
    )
    with pytest.raises(ApprovalRequired, match="does not match"):
        await session.submit(request, approval=wrong_url)
    assert not any(call[0] == "submit" for call in runtime.calls)


async def test_submit_requires_approval_before_availability_and_validates_url() -> None:
    request = _submit_request()
    unavailable = create_session(OWNER, runtime=UnavailableBrowserRuntime("no driver"))
    with pytest.raises(ApprovalRequired):
        await unavailable.submit(request)

    record = ApprovalRecord(
        approval_id="approval-1",
        owner_id=OWNER,
        action="submit",
        url=SUBMIT_URL,
    )
    with pytest.raises(BrowserUnavailable, match="no driver"):
        await unavailable.submit(request, approval=record)

    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()
    unsafe_request = _submit_request(url="http://127.0.0.1/admin")
    generic_record = ApprovalRecord(
        approval_id="approval-2",
        owner_id=OWNER,
        action="submit",
        url=None,
    )
    with pytest.raises(InvalidBrowserURLError):
        await session.submit(unsafe_request, approval=generic_record)
    assert not any(call[0] == "submit" for call in runtime.calls)


async def test_approved_submit_is_allowed_through_fake_driver() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()
    request = _submit_request()
    record = ApprovalRecord(
        approval_id="approval-123",
        owner_id=OWNER,
        action="submit",
        url=SUBMIT_URL,
        note="owner approved contact form",
    )
    result = await session.submit(request, approval=record)
    assert result["executed"] is True
    assert result["approved"] is True
    assert result["approval_id"] == "approval-123"
    assert result["action"] == "submit"
    assert result["url"] == SUBMIT_URL
    assert result["owner_id"] == OWNER
    assert result["requires_approval"] is True
    assert result["side_effects"] == ["form_submission"]
    assert result["fields"]["password"] == "***REDACTED***"
    assert "raw-secret" not in repr(result)
    assert result["driver_result"] == {
        "ok": True,
        "executed": True,
        "approval_id": "approval-123",
    }
    assert runtime.calls.count(("submit", "submit", "approval-123")) == 1

    # Convenience wrapper delegates through the same gate.
    second = ApprovalRecord(
        approval_id="approval-456",
        owner_id=OWNER,
        action="submit",
        url=SUBMIT_URL,
    )
    wrapped = await session.submit_form(
        {"email": "owner@example.com"},
        url=SUBMIT_URL,
        approval=second,
    )
    assert wrapped["executed"] is True
    assert wrapped["approval_id"] == "approval-456"
    assert ("submit", "submit", "approval-456") in runtime.calls


async def test_account_creation_and_publication_require_approval_records() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    await session.start()

    with pytest.raises(ApprovalRequired):
        await session.create_account(
            url="https://example.com/signup",
            fields={"email": "owner@example.com"},
        )
    with pytest.raises(ApprovalRequired):
        await session.publish(url="https://example.com/blog/post")
    with pytest.raises(ApprovalRequired):
        await session.run_external_action(
            "account_creation",
            url="https://example.com/signup",
        )
    assert not any(call[0] == "execute_external" for call in runtime.calls)

    account_record = ApprovalRecord(
        approval_id="approval-acct",
        owner_id=OWNER,
        action="account_creation",
        url="https://example.com/signup",
    )
    account_result = await session.create_account(
        url="https://example.com/signup",
        fields={"email": "owner@example.com"},
        approval=account_record,
    )
    assert account_result["executed"] is True
    assert account_result["action"] == "account_creation"
    assert account_result["approval_id"] == "approval-acct"
    assert (
        "execute_external",
        "account_creation",
        "https://example.com/signup",
        "approval-acct",
    ) in runtime.calls

    publish_record = ApprovalRecord(
        approval_id="approval-pub",
        owner_id=OWNER,
        action="publication",
        url="https://example.com/blog/post",
    )
    publish_result = await session.publish(
        url="https://example.com/blog/post",
        fields={"title": "Hello"},
        approval=publish_record,
    )
    assert publish_result["executed"] is True
    assert publish_result["action"] == "publication"
    assert (
        "execute_external",
        "publication",
        "https://example.com/blog/post",
        "approval-pub",
    ) in runtime.calls


def test_approval_record_validation() -> None:
    with pytest.raises(ValueError, match="approval_id"):
        ApprovalRecord(approval_id=" ", owner_id=OWNER, action="submit")
    with pytest.raises(ValueError, match="owner_id"):
        ApprovalRecord(approval_id="a", owner_id="", action="submit")
    with pytest.raises(ValueError, match="external-effect"):
        ApprovalRecord(approval_id="a", owner_id=OWNER, action="navigate")
    with pytest.raises(ValueError):
        ApprovalRecord(approval_id="a", owner_id=OWNER, action="teleport")
    with pytest.raises(InvalidBrowserURLError):
        ApprovalRecord(
            approval_id="a",
            owner_id=OWNER,
            action="submit",
            url="http://127.0.0.1/admin",
        )

    record = ApprovalRecord(
        approval_id="a",
        owner_id=OWNER,
        action="SUBMIT",
        url=SUBMIT_URL,
    )
    assert record.action == "submit"
    assert record.matches("submit", owner_id=OWNER, url=SUBMIT_URL) is True
    assert record.matches("submit", owner_id=OTHER_OWNER, url=SUBMIT_URL) is False
    assert record.matches("submit", owner_id=OWNER, url="https://example.com/x") is False
    assert record.matches("publication", owner_id=OWNER, url=SUBMIT_URL) is False
    assert record.to_dict()["approval_id"] == "a"


def test_require_approval_rejects_read_only_and_unknown_actions() -> None:
    session = BrowserSession(FakeRuntime(), owner_id=OWNER)
    with pytest.raises(ValueError, match="not an external-effect action"):
        session.require_approval("navigate", None, url="https://example.com")
    with pytest.raises(ValueError):
        session.require_approval("teleport", None, url="https://example.com")
    with pytest.raises(ValueError, match="non-empty"):
        session.require_approval("  ", None)
    with pytest.raises(InvalidBrowserURLError):
        session.require_approval(
            "submit",
            ApprovalRecord(
                approval_id="a",
                owner_id=OWNER,
                action="submit",
                url=SUBMIT_URL,
            ),
            url="http://127.0.0.1/",
        )


# ---------------------------------------------------------------------------
# Honest unavailable behavior
# ---------------------------------------------------------------------------


async def test_unavailable_session_fails_closed_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(BROWSER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(BROWSER_RUNTIME_ENV, raising=False)
    session = create_session(OWNER)
    assert session.status is BrowserRuntimeStatus.NONE
    assert session.available is False
    assert session.started is False
    assert session.reason

    await session.stop()  # safe no-op
    with pytest.raises(BrowserUnavailable):
        await session.start()
    with pytest.raises(InvalidBrowserURLError):
        await session.navigate("http://127.0.0.1/")
    with pytest.raises(BrowserUnavailable):
        await session.navigate("https://example.com")
    with pytest.raises(BrowserUnavailable):
        await session.snapshot()
    with pytest.raises(BrowserUnavailable):
        await session.click("#submit")
    with pytest.raises(BrowserUnavailable):
        await session.fill("#email", "owner@example.com")
    with pytest.raises(BrowserUnavailable):
        await session.extract("list prices")
    with pytest.raises(BrowserUnavailable):
        await session.screenshot()
    with pytest.raises(BrowserUnavailable):
        await session.fill_form(
            {"email": "owner@example.com"},
            url="https://example.com/form",
            dry_run=False,
        )

    # Dry-run preview remains available and honestly reports no execution.
    preview = session.preview_fill({"email": "owner@example.com"})
    assert preview["dry_run"] is True
    assert preview["executed"] is False
    assert preview["driver_available"] is False
    assert preview["driver"] is None


async def test_unavailable_session_without_subprocess_or_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unavailable session must not touch processes or network")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "call", boom)
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.delenv(BROWSER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(BROWSER_RUNTIME_ENV, raising=False)

    session = create_session(OWNER)
    assert session.status is BrowserRuntimeStatus.NONE
    await session.stop()
    with pytest.raises(BrowserUnavailable):
        await session.start()
    with pytest.raises(BrowserUnavailable):
        await session.navigate("https://example.com")
    with pytest.raises(BrowserUnavailable):
        await session.screenshot()
    preview = session.preview_fill({"email": "owner@example.com"})
    assert preview["executed"] is False


async def test_create_session_reuses_runtime_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(BROWSER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(BROWSER_RUNTIME_ENV, raising=False)
    session = create_session(OWNER, env={})
    assert session.status is BrowserRuntimeStatus.NONE
    assert session.available is False
    assert "disabled" in session.reason

    runtime = FakeRuntime()
    injected = create_session(OWNER, runtime=runtime)
    assert injected.status is BrowserRuntimeStatus.BROWSER_USE
    with pytest.raises(TypeError, match="not both"):
        create_session(OWNER, runtime=runtime, adapter=runtime)

    # Enabled env + detected driver flows through browser_runtime detection.
    monkeypatch.setattr(
        browser_runtime.importlib.util,
        "find_spec",
        lambda name: object() if name == "browser_use" else None,
    )
    monkeypatch.setattr(
        browser_runtime.shutil,
        "which",
        lambda name: "/usr/bin/chromium" if name == "chromium" else None,
    )
    env = {BROWSER_ENABLED_ENV: "true", BROWSER_RUNTIME_ENV: "browser_use"}
    adapter = FakeRuntime()
    detected = create_session(OWNER, adapter=adapter, env=env)
    assert detected.status is BrowserRuntimeStatus.BROWSER_USE
    assert detected.available is True
    await detected.start()
    assert ("start",) in adapter.calls

    with pytest.raises(BrowserUnavailable, match="no execution adapter"):
        create_session(OWNER, env=env)


# ---------------------------------------------------------------------------
# Lifecycle cleanup and manager owner scoping
# ---------------------------------------------------------------------------


async def test_session_context_manager_starts_and_cleans_up() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    async with session as entered:
        assert entered is session
        assert session.started is True
        await session.navigate("https://example.com")
        assert runtime.calls.count(("start",)) == 1
    assert session.started is False
    assert session.current_page is None
    assert runtime.calls.count(("stop",)) == 1
    await session.stop()
    assert runtime.calls.count(("stop",)) == 1
    with pytest.raises(BrowserRuntimeNotStarted):
        await session.snapshot()
    with pytest.raises(BrowserRuntimeNotStarted):
        await session.screenshot()


async def test_session_context_manager_stops_on_exception() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    with pytest.raises(RuntimeError, match="boom"):
        async with session:
            raise RuntimeError("boom")
    assert session.started is False
    assert ("stop",) in runtime.calls


async def test_session_start_and_stop_failures_are_retryable() -> None:
    runtime = FakeRuntime()
    session = BrowserSession(runtime, owner_id=OWNER)
    runtime.start_error = RuntimeError("launch failed")
    with pytest.raises(RuntimeError, match="launch failed"):
        await session.start()
    assert session.started is False
    runtime.start_error = None
    await session.start()
    assert session.started is True

    runtime.stop_error = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="close failed"):
        await session.stop()
    assert session.started is True
    runtime.stop_error = None
    await session.stop()
    assert session.started is False


async def test_manager_scopes_sessions_by_owner_and_cleans_up() -> None:
    created: list[FakeRuntime] = []

    def factory() -> FakeRuntime:
        runtime = FakeRuntime()
        created.append(runtime)
        return runtime

    manager = BrowserSessionManager(runtime_factory=factory)
    first = manager.create(OWNER, session_id="owner-1-session")
    second = manager.create(OTHER_OWNER, session_id="owner-2-session")
    assert first.owner_id == OWNER
    assert second.owner_id == OTHER_OWNER
    assert manager.get(OWNER, "owner-1-session") is first
    assert manager.sessions_for(OWNER) == (first,)
    assert manager.sessions_for(OTHER_OWNER) == (second,)

    with pytest.raises(SessionOwnerError):
        manager.get(OTHER_OWNER, "owner-1-session")
    with pytest.raises(SessionOwnerError):
        await manager.close(OTHER_OWNER, "owner-1-session")
    with pytest.raises(KeyError):
        manager.get(OWNER, "missing")

    await first.start()
    await second.start()
    await manager.close(OWNER, "owner-1-session")
    assert first.started is False
    assert ("stop",) in created[0].calls
    with pytest.raises(KeyError):
        manager.get(OWNER, "owner-1-session")

    await manager.close_all()
    assert second.started is False
    assert ("stop",) in created[1].calls
    assert manager.sessions_for(OTHER_OWNER) == ()


async def test_manager_context_manager_closes_all_sessions() -> None:
    created: list[FakeRuntime] = []

    def factory() -> FakeRuntime:
        runtime = FakeRuntime()
        created.append(runtime)
        return runtime

    async with BrowserSessionManager(runtime_factory=factory) as manager:
        first = manager.create(OWNER, session_id="s1")
        second = manager.create(OTHER_OWNER, session_id="s2")
        await first.start()
        await second.start()
    assert first.started is False
    assert second.started is False
    assert ("stop",) in created[0].calls
    assert ("stop",) in created[1].calls


def test_manager_rejects_duplicate_session_id() -> None:
    manager = BrowserSessionManager(runtime_factory=FakeRuntime)
    manager.create(OWNER, session_id="dup")
    with pytest.raises(ValueError, match="already exists"):
        manager.create(OTHER_OWNER, session_id="dup")


# ---------------------------------------------------------------------------
# No driver / network / subprocess imports in the session module
# ---------------------------------------------------------------------------


def test_module_has_no_subprocess_network_or_driver_imports() -> None:
    source_path = Path(inspect.getfile(browser_session))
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
        "browser_use",
        "browser_harness",
        "requests",
        "httpx",
        "urllib3",
        "socket",
        "subprocess",
        "webbrowser",
    }
    assert imported.isdisjoint(forbidden), imported & forbidden
