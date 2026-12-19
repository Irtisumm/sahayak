"""Contained, owner-scoped browser session contract for Phase 7A.

This module layers session containment on top of :mod:`apps.browser_runtime`:

* Runtime detection and adapter wiring stay in ``apps/browser_runtime.py``;
  this module never probes for modules, binaries, Chromium or Node.
* A :class:`BrowserSession` is bound to one owner and requires an explicit
  ``start()`` / ``stop()`` lifecycle.  It fails closed with
  :class:`BrowserUnavailable` when the supplied runtime is disabled or absent.
* URLs are validated with ``browser_contract.validate_browser_url`` before any
  driver call.
* Read-only navigation, snapshot, extraction and form filling are
  approval-free.  Form fill has a dry-run preview that redacts sensitive
  fields and never touches the driver.
* Submission, account creation, publication and other external effects require
  an explicit owner-scoped :class:`ApprovalRecord`; booleans and bare token
  strings are not accepted as approval.
* Screenshots return raw bytes together with honest metadata (MIME type,
  dimensions when parseable, byte length, SHA-256, page URL/title, UTC time).

No browser is launched, no socket is opened and no driver module is imported by
this module.  Tests exercise it only through an in-memory fake runtime.
"""

from __future__ import annotations

import hashlib
import inspect
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from apps import browser_contract, browser_runtime
from apps.browser_contract import (
    ApprovalRequired,
    BrowserAction,
    BrowserRequest,
    requires_approval,
    validate_browser_url,
)
from apps.browser_runtime import (
    BrowserPage,
    BrowserRuntime,
    BrowserRuntimeNotStarted,
    BrowserRuntimeStatus,
    BrowserUnavailable,
    RuntimeLifecycle,
    authorize_action,
    validate_runtime_protocol,
)

SCHEMA = "sahayak.phase07.browser_session.v1"
SCREENSHOT_SCHEMA = "sahayak.phase07.browser_screenshot.v1"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_GIF_SIGNATURES = (b"GIF87a", b"GIF89a")


class SessionOwnerError(PermissionError):
    """Raised when a browser session is accessed by a different owner."""


def _require_non_empty(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_fields(fields: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(fields, Mapping):
        raise TypeError("fields must be a mapping of name -> value")
    normalized: dict[str, str] = {}
    for key, value in fields.items():
        normalized[str(key)] = "" if value is None else str(value)
    return normalized


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """Owner-scoped proof of approval for one external-effect action.

    ``action`` must be an external-effect action recognized by
    :func:`apps.browser_contract.requires_approval` (for example ``submit``,
    ``account_creation`` or ``publication``).  ``url`` pins the destination so
    an approval cannot be replayed against another page.
    """

    approval_id: str
    owner_id: str
    action: str
    url: str | None = None
    note: str = ""

    def __post_init__(self) -> None:
        approval_id = _require_non_empty(self.approval_id, "approval_id")
        owner_id = _require_non_empty(self.owner_id, "owner_id")
        if not isinstance(self.action, str) or not self.action.strip():
            raise ValueError("action must be a non-empty string")
        action = self.action.strip().lower()
        if not requires_approval(action):
            raise ValueError(
                f"ApprovalRecord action {action!r} is not an external-effect action"
            )
        if self.url is not None:
            validate_browser_url(self.url)
        if not isinstance(self.note, str):
            raise TypeError("note must be a string")
        object.__setattr__(self, "approval_id", approval_id)
        object.__setattr__(self, "owner_id", owner_id)
        object.__setattr__(self, "action", action)

    def matches(
        self,
        action: str,
        *,
        owner_id: str | None = None,
        url: str | None = None,
    ) -> bool:
        """Return True only when owner, action and destination all match."""

        if not isinstance(action, str):
            return False
        if self.action != action.strip().lower():
            return False
        if owner_id is not None and self.owner_id != owner_id:
            return False
        return self.url is not None and self.url == url

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "owner_id": self.owner_id,
            "action": self.action,
            "url": self.url,
            "note": self.note,
        }


def _image_metadata(data: bytes) -> tuple[str, int | None, int | None]:
    """Infer MIME type and dimensions from image bytes without external deps."""

    if data.startswith(_PNG_SIGNATURE):
        width: int | None = None
        height: int | None = None
        if len(data) >= 24 and data[12:16] == b"IHDR":
            width = int.from_bytes(data[16:20], "big")
            height = int.from_bytes(data[20:24], "big")
        return "image/png", width, height
    if data.startswith(_JPEG_SIGNATURE):
        return "image/jpeg", None, None
    if data.startswith(_GIF_SIGNATURES):
        width = int.from_bytes(data[6:8], "little") if len(data) >= 10 else None
        height = int.from_bytes(data[8:10], "little") if len(data) >= 10 else None
        return "image/gif", width, height
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", None, None
    return "application/octet-stream", None, None


@dataclass(frozen=True, slots=True)
class Screenshot:
    """Raw screenshot bytes plus honest metadata."""

    data: bytes
    mime_type: str
    byte_length: int
    sha256: str
    width: int | None
    height: int | None
    url: str | None
    title: str
    captured_at: str
    schema: str = SCREENSHOT_SCHEMA

    @property
    def size(self) -> tuple[int, int] | None:
        if self.width is None or self.height is None:
            return None
        return (self.width, self.height)

    def metadata(self) -> dict[str, Any]:
        """Return JSON-safe metadata without the image bytes."""

        return {
            "schema": self.schema,
            "mime_type": self.mime_type,
            "byte_length": self.byte_length,
            "sha256": self.sha256,
            "width": self.width,
            "height": self.height,
            "url": self.url,
            "title": self.title,
            "captured_at": self.captured_at,
        }

    def to_dict(self, *, include_data: bool = False) -> dict[str, Any]:
        payload = self.metadata()
        if include_data:
            payload["data"] = self.data
        return payload


class BrowserSession:
    """Owner-scoped, approval-gated wrapper around a ``BrowserRuntime``.

    The session enforces its own lifecycle and containment checks in addition
    to any guards inside the supplied runtime.  It never starts a browser until
    :meth:`start` is called and never executes an external effect without a
    matching :class:`ApprovalRecord`.
    """

    def __init__(
        self,
        runtime: BrowserRuntime,
        *,
        owner_id: str,
        session_id: str | None = None,
    ) -> None:
        self._owner_id = _require_non_empty(owner_id, "owner_id")
        validate_runtime_protocol(runtime)
        self._runtime = runtime
        if session_id is None:
            resolved_session_id = f"browser-{uuid.uuid4().hex[:12]}"
        else:
            resolved_session_id = _require_non_empty(session_id, "session_id")
        self._session_id = resolved_session_id
        self._lifecycle = RuntimeLifecycle()
        self._current_page: BrowserPage | None = None

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def status(self) -> BrowserRuntimeStatus:
        return self._runtime.status

    @property
    def available(self) -> bool:
        return self.status is not BrowserRuntimeStatus.NONE

    @property
    def reason(self) -> str:
        raw = getattr(self._runtime, "reason", None)
        if isinstance(raw, str) and raw:
            return raw
        if not self.available:
            return "browser runtime unavailable: no contained browser driver is configured"
        return f"browser runtime available: {self.status.value}"

    @property
    def started(self) -> bool:
        return self._lifecycle.started

    @property
    def current_page(self) -> BrowserPage | None:
        return self._current_page

    @property
    def current_url(self) -> str | None:
        return self._current_page.url if self._current_page is not None else None

    def ensure_owner(self, owner_id: str) -> None:
        """Raise :class:`SessionOwnerError` unless *owner_id* owns this session."""

        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        if owner_id != self._owner_id:
            raise SessionOwnerError(
                f"Browser session {self._session_id!r} is not owned by this owner"
            )

    def _require_ready(self, operation: str) -> None:
        if not self.available:
            raise BrowserUnavailable(f"{operation} unavailable: {self.reason}")
        self._lifecycle.require_started(operation)

    async def start(self) -> None:
        if self._lifecycle.started:
            return
        if not self.available:
            raise BrowserUnavailable(f"start unavailable: {self.reason}")
        await self._runtime.start()
        self._lifecycle.mark_started()

    async def stop(self) -> None:
        if not self._lifecycle.started:
            return
        await self._runtime.stop()
        self._lifecycle.mark_stopped()
        self._current_page = None

    async def close(self) -> None:
        await self.stop()

    async def __aenter__(self) -> BrowserSession:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.stop()

    async def navigate(self, url: str) -> BrowserPage:
        validated = validate_browser_url(url)
        self._require_ready("navigate")
        page = await self._runtime.navigate(validated)
        if not isinstance(page, BrowserPage):
            raise TypeError("browser driver navigate must return a BrowserPage")
        self._current_page = page
        return page

    async def snapshot(self) -> str:
        self._require_ready("snapshot")
        result = await self._runtime.snapshot()
        if not isinstance(result, str):
            raise TypeError("browser driver snapshot must return a string")
        return result

    async def click(self, ref: str) -> None:
        _require_non_empty(ref, "ref")
        self._require_ready("click")
        await self._runtime.click(ref)

    async def fill(self, ref: str, text: str) -> None:
        _require_non_empty(ref, "ref")
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        # Read-only fill: validate through the shared contract preview.
        authorize_action(BrowserRequest(action=BrowserAction.FILL, ref=ref, text=text))
        self._require_ready("fill")
        await self._runtime.fill(ref, text)

    async def extract(self, instruction: str) -> dict[str, Any]:
        _require_non_empty(instruction, "instruction")
        self._require_ready("extract")
        result = await self._runtime.extract(instruction)
        if not isinstance(result, dict):
            raise TypeError("browser driver extract must return a dict")
        return result

    async def screenshot(self) -> Screenshot:
        self._require_ready("screenshot")
        raw = await self._runtime.screenshot()
        if not isinstance(raw, bytes):
            raise TypeError("browser driver screenshot must return bytes")
        if not raw:
            raise ValueError("browser driver screenshot returned no bytes")
        mime_type, width, height = _image_metadata(raw)
        page = self._current_page
        return Screenshot(
            data=raw,
            mime_type=mime_type,
            byte_length=len(raw),
            sha256=hashlib.sha256(raw).hexdigest(),
            width=width,
            height=height,
            url=page.url if page is not None else None,
            title=page.title if page is not None else "",
            captured_at=_utc_now(),
        )

    async def screenshot_bytes(self) -> bytes:
        return (await self.screenshot()).data

    def preview_fill(
        self,
        fields: Mapping[str, str],
        *,
        url: str | None = None,
    ) -> dict[str, Any]:
        """Return a dry-run form-fill preview; never touches the driver.

        Sensitive field values are redacted by ``browser_contract.prepare_action``.
        """

        normalized = _normalize_fields(fields)
        preview = browser_contract.prepare_action(
            BrowserRequest(action=BrowserAction.FILL, url=url, fields=normalized)
        )
        return {
            **preview,
            "driver_available": self.available,
            "driver": self.status.value if self.available else None,
            "session_id": self._session_id,
            "owner_id": self._owner_id,
        }

    async def fill_form(
        self,
        fields: Mapping[str, str],
        *,
        url: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Preview (default) or fill form fields without submitting.

        Dry-run is the default so accidental live form filling requires an
        explicit ``dry_run=False``.
        """

        normalized = _normalize_fields(fields)
        preview = self.preview_fill(normalized, url=url)
        if dry_run:
            return preview
        self._require_ready("fill_form")
        for name, value in normalized.items():
            await self._runtime.fill(name, value)
        return {
            "schema": SCHEMA,
            "action": BrowserAction.FILL.value,
            "kind": BrowserAction.FILL.kind,
            "url": preview["url"],
            "owner_id": self._owner_id,
            "session_id": self._session_id,
            "dry_run": False,
            "executed": True,
            "submitted": False,
            "requires_approval": False,
            "approved": False,
            "approval_id": None,
            "side_effects": [],
            "fields": preview["preview"]["fields"],
            "redacted_fields": preview["preview"]["redacted_fields"],
            "driver_available": self.available,
            "driver": self.status.value if self.available else None,
            "note": "Filled form fields without submitting; no submission occurred.",
        }

    def require_approval(
        self,
        action: str,
        approval: ApprovalRecord | None = None,
        *,
        url: str | None = None,
    ) -> ApprovalRecord:
        """Validate an owner-scoped approval record for an external effect."""

        if not isinstance(action, str) or not action.strip():
            raise ValueError("action must be a non-empty string")
        normalized = action.strip().lower()
        if url is not None:
            validate_browser_url(url)
        if not requires_approval(normalized):
            raise ValueError(
                f"Action {normalized!r} is not an external-effect action"
            )
        if url is None:
            raise ApprovalRequired(
                normalized,
                url=None,
                reason=(
                    f"External effect {normalized!r} must be pinned to an explicit "
                    "destination URL before approval can be checked."
                ),
            )
        if approval is None:
            raise ApprovalRequired(
                normalized,
                url=url,
                reason=(
                    f"External effect {normalized!r} requires an explicit owner "
                    "ApprovalRecord before execution."
                ),
            )
        if not isinstance(approval, ApprovalRecord):
            raise TypeError(
                "approval must be an ApprovalRecord; booleans and token strings "
                "are not accepted as approval"
            )
        if approval.owner_id != self._owner_id:
            raise ApprovalRequired(
                normalized,
                url=url,
                reason="Approval record is not scoped to this session owner.",
            )
        if not approval.matches(normalized, owner_id=self._owner_id, url=url):
            raise ApprovalRequired(
                normalized,
                url=url,
                reason=(
                    "Approval record does not match the requested action and "
                    "destination."
                ),
            )
        return approval

    async def submit(
        self,
        request: BrowserRequest,
        *,
        approval: ApprovalRecord | None = None,
    ) -> dict[str, Any]:
        """Execute an approved form submission through the runtime driver."""

        if not isinstance(request, BrowserRequest):
            raise TypeError("submit expects a BrowserRequest")
        if request.action is not BrowserAction.SUBMIT:
            raise ValueError("BrowserSession.submit requires a submit action")
        record = self.require_approval(
            BrowserAction.SUBMIT.value,
            approval,
            url=request.url,
        )
        preview = authorize_action(request, approved=record.approval_id)
        self._require_ready("submit")
        submit_impl = getattr(self._runtime, "submit", None)
        if submit_impl is None or not callable(submit_impl):
            raise BrowserUnavailable(
                "configured browser driver does not implement submit"
            )
        result = submit_impl(request, approved=record.approval_id)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            raise TypeError("browser driver submit must return a dict")
        return {
            "schema": SCHEMA,
            "action": request.kind,
            "url": preview["url"],
            "owner_id": self._owner_id,
            "session_id": self._session_id,
            "approval_id": record.approval_id,
            "approved": True,
            "executed": True,
            "requires_approval": True,
            "side_effects": preview["side_effects"],
            "fields": preview["preview"]["fields"],
            "redacted_fields": preview["preview"]["redacted_fields"],
            "driver_available": True,
            "driver_result": result,
        }

    async def submit_form(
        self,
        fields: Mapping[str, str] | None = None,
        *,
        url: str | None = None,
        approval: ApprovalRecord | None = None,
    ) -> dict[str, Any]:
        """Convenience wrapper building a submit request and delegating to submit."""

        normalized = _normalize_fields(fields) if fields is not None else {}
        request = BrowserRequest(
            action=BrowserAction.SUBMIT,
            url=url,
            fields=normalized,
            approval_id=(
                approval.approval_id if isinstance(approval, ApprovalRecord) else None
            ),
        )
        return await self.submit(request, approval=approval)

    async def run_external_action(
        self,
        action: str,
        *,
        approval: ApprovalRecord | None = None,
        url: str | None = None,
        fields: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Gate and run an external-effect action such as account creation."""

        record = self.require_approval(action, approval, url=url)
        normalized_fields = _normalize_fields(fields) if fields is not None else {}
        if record.action == BrowserAction.SUBMIT.value:
            request = BrowserRequest(
                action=BrowserAction.SUBMIT,
                url=url,
                fields=normalized_fields,
                approval_id=record.approval_id,
            )
            return await self.submit(request, approval=record)
        self._require_ready(record.action)
        executor = getattr(self._runtime, "execute_external", None)
        if executor is None or not callable(executor):
            raise BrowserUnavailable(
                f"{record.action} unavailable: configured browser driver does "
                "not implement external actions"
            )
        result = executor(
            record.action,
            url=url,
            fields=normalized_fields,
            approval=record,
        )
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            raise TypeError("browser driver execute_external must return a dict")
        return {
            "schema": SCHEMA,
            "action": record.action,
            "url": url,
            "owner_id": self._owner_id,
            "session_id": self._session_id,
            "approval_id": record.approval_id,
            "approved": True,
            "executed": True,
            "requires_approval": True,
            "side_effects": [record.action],
            "driver_available": True,
            "driver_result": result,
        }

    async def create_account(
        self,
        *,
        url: str | None = None,
        fields: Mapping[str, str] | None = None,
        approval: ApprovalRecord | None = None,
    ) -> dict[str, Any]:
        return await self.run_external_action(
            "account_creation",
            approval=approval,
            url=url,
            fields=fields,
        )

    async def publish(
        self,
        *,
        url: str | None = None,
        fields: Mapping[str, str] | None = None,
        approval: ApprovalRecord | None = None,
    ) -> dict[str, Any]:
        return await self.run_external_action(
            "publication",
            approval=approval,
            url=url,
            fields=fields,
        )


def create_session(
    owner_id: str,
    *,
    runtime: BrowserRuntime | None = None,
    adapter: BrowserRuntime | None = None,
    env: Mapping[str, str] | None = None,
) -> BrowserSession:
    """Create an owner-scoped session, reusing ``browser_runtime`` detection.

    When *runtime* is omitted, :func:`apps.browser_runtime.create_runtime` is
    called so disabled/unavailable configurations honestly produce an
    unavailable session instead of a false driver claim.
    """

    if runtime is not None and adapter is not None:
        raise TypeError("pass either runtime or adapter, not both")
    if runtime is None:
        runtime = browser_runtime.create_runtime(env=env, adapter=adapter)
    return BrowserSession(runtime, owner_id=owner_id)


class BrowserSessionManager:
    """Owner-scoped in-memory registry of contained browser sessions."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        runtime_factory: Callable[[], BrowserRuntime] | None = None,
    ) -> None:
        self._env = env
        self._runtime_factory = runtime_factory
        self._sessions: dict[str, BrowserSession] = {}

    def create(
        self,
        owner_id: str,
        *,
        runtime: BrowserRuntime | None = None,
        session_id: str | None = None,
    ) -> BrowserSession:
        _require_non_empty(owner_id, "owner_id")
        if runtime is not None:
            selected = runtime
        elif self._runtime_factory is not None:
            selected = self._runtime_factory()
        else:
            selected = browser_runtime.create_runtime(env=self._env)
        session = BrowserSession(
            selected,
            owner_id=owner_id,
            session_id=session_id,
        )
        if session.session_id in self._sessions:
            raise ValueError(f"Browser session {session.session_id!r} already exists")
        self._sessions[session.session_id] = session
        return session

    def get(self, owner_id: str, session_id: str) -> BrowserSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"Unknown browser session {session_id!r}")
        session.ensure_owner(owner_id)
        return session

    def sessions_for(self, owner_id: str) -> tuple[BrowserSession, ...]:
        _require_non_empty(owner_id, "owner_id")
        return tuple(
            session
            for session in self._sessions.values()
            if session.owner_id == owner_id
        )

    async def close(self, owner_id: str, session_id: str) -> None:
        session = self.get(owner_id, session_id)
        await session.stop()
        self._sessions.pop(session_id, None)

    async def close_all(self) -> None:
        first_error: Exception | None = None
        for session in list(self._sessions.values()):
            try:
                await session.stop()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                continue
            self._sessions.pop(session.session_id, None)
        if first_error is not None:
            raise first_error

    async def __aenter__(self) -> BrowserSessionManager:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close_all()


__all__ = [
    "SCHEMA",
    "SCREENSHOT_SCHEMA",
    "ApprovalRecord",
    "BrowserRuntimeNotStarted",
    "BrowserSession",
    "BrowserSessionManager",
    "Screenshot",
    "SessionOwnerError",
    "create_session",
]
