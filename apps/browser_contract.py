"""Contained browser-action contract for Phase 7A (no browser driver).

The Hermes worker image has no browser binary, the research proxy is HTTP
egress only, and Hermes ``browser``/``computer_use`` tools are forbidden by
policy.  This module therefore defines the *contract* the lead can wire to a
real driver later:

* :class:`BrowserAction` / :class:`BrowserRequest` — the only actions the
  assistant may request.
* :func:`validate_browser_url` — http(s) only, no credentials, no
  loopback/private/link-local hosts, no ``file:``/``data:``/``javascript:``.
* :func:`requires_approval` — read-only actions are free; submission, account
  creation, publication and other external effects require owner approval.
* :func:`prepare_action` — always returns a dry-run preview or raises
  :class:`ApprovalRequired`.  It never navigates, fills or submits anything and
  never opens a network connection.

See ``docs/phase07/BROWSER_GAP.md`` for the exact blocker and the minimal next
step to enable a contained browser.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, cast
from urllib.parse import urlsplit

SCHEMA = "sahayak.phase07.browser_action.v1"

#: No browser driver is installed in the Hermes worker image today.
BROWSER_DRIVER_AVAILABLE = False

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_FORBIDDEN_SCHEMES = frozenset(
    {"file", "data", "javascript", "vbscript", "about", "blob", "ftp", "ws", "wss"}
)
_LOCAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
    }
)
_LOCAL_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
)
_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$")

_SENSITIVE_FIELD_MARKERS = (
    "pass",
    "secret",
    "token",
    "api_key",
    "apikey",
    "cvv",
    "cvc",
    "card",
    "pin",
)


class BrowserAction(StrEnum):
    """Actions a contained browser session may be asked to perform."""

    NAVIGATE = "navigate"
    SNAPSHOT = "snapshot"
    EXTRACT = "extract"
    FILL = "fill"
    SUBMIT = "submit"

    @property
    def kind(self) -> str:
        """String kind used in previews and approval records."""

        return self.value


# Alias for callers that refer to the action kind rather than the enum.
ActionKind = BrowserAction


class InvalidBrowserURLError(ValueError):
    """Raised when a URL is not safe for a contained browser session."""


class ApprovalRequired(Exception):
    """Raised when an external-effect action has no owner approval."""

    def __init__(
        self,
        action: BrowserAction | str,
        *,
        url: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.action = action.value if isinstance(action, BrowserAction) else str(action)
        self.url = url
        self.reason = reason or (
            f"Action {self.action!r} has an external side effect and requires "
            "explicit owner approval before execution."
        )
        super().__init__(self.reason)


@dataclass(frozen=True)
class BrowserRequest:
    """A single requested browser action (never executed by this module)."""

    action: BrowserAction | str
    url: str | None = None
    ref: str | None = None
    text: str | None = None
    instruction: str | None = None
    fields: Mapping[str, str] = field(default_factory=dict)
    approval_id: str | None = None

    def __post_init__(self) -> None:
        action = self.action
        if isinstance(action, str):
            try:
                action = BrowserAction(action.strip().lower())
            except ValueError as exc:
                valid = ", ".join(item.value for item in BrowserAction)
                raise ValueError(
                    f"Unsupported browser action {self.action!r}; expected one of: {valid}"
                ) from exc
        elif not isinstance(action, BrowserAction):
            raise TypeError("BrowserRequest.action must be a BrowserAction or string")
        object.__setattr__(self, "action", action)
        if self.fields is None:
            object.__setattr__(self, "fields", {})
        elif not isinstance(self.fields, Mapping):
            raise TypeError("BrowserRequest.fields must be a mapping of name -> value")

    @property
    def kind(self) -> str:
        return cast(BrowserAction, self.action).value


def validate_browser_url(url: str) -> str:
    """Validate a URL for browser navigation; return it unchanged when safe.

    Rejects non-http(s) schemes, credentials, control characters, whitespace,
    backslashes, empty hosts, ambiguous numeric hosts, loopback/private/
    link-local/reserved IP literals and local/internal hostnames.  DNS
    resolution is intentionally not performed here (no network); the egress
    proxy must apply the same private-address guard after resolution.
    """

    if not isinstance(url, str) or not url:
        raise InvalidBrowserURLError("Browser URL must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise InvalidBrowserURLError("Browser URL must not contain control characters")
    if any(ch.isspace() for ch in url):
        raise InvalidBrowserURLError("Browser URL must not contain whitespace")
    if "\\" in url:
        raise InvalidBrowserURLError("Browser URL must not contain backslashes")

    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise InvalidBrowserURLError(f"Malformed browser URL: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme in _FORBIDDEN_SCHEMES:
        raise InvalidBrowserURLError(f"URL scheme {scheme!r} is not allowed")
    if scheme not in _ALLOWED_SCHEMES:
        raise InvalidBrowserURLError(
            "Browser URL must use http or https (relative URLs are not allowed)"
        )

    netloc = parts.netloc
    if "@" in netloc or parts.username is not None or parts.password is not None:
        raise InvalidBrowserURLError("Browser URL must not contain credentials")

    try:
        _ = parts.port  # triggers ValueError for malformed/out-of-range ports
    except ValueError as exc:
        raise InvalidBrowserURLError(f"Invalid port in browser URL: {exc}") from exc

    host = (parts.hostname or "").strip().lower()
    if not host:
        raise InvalidBrowserURLError("Browser URL must include a host")
    host = host.rstrip(".")

    if host in _LOCAL_HOSTNAMES or host.endswith(_LOCAL_HOST_SUFFIXES):
        raise InvalidBrowserURLError(f"Local host {host!r} is not allowed")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise InvalidBrowserURLError(f"Non-public IP address {host!r} is not allowed")
    else:
        if _NUMERIC_HOST_RE.match(host):
            raise InvalidBrowserURLError(
                f"Ambiguous numeric host {host!r} is not allowed"
            )
        if "." not in host:
            raise InvalidBrowserURLError(
                f"Single-label host {host!r} is not allowed"
            )

    return url


_READ_ONLY_ACTIONS = frozenset(
    {
        BrowserAction.NAVIGATE,
        BrowserAction.SNAPSHOT,
        BrowserAction.EXTRACT,
        BrowserAction.FILL,
    }
)
_APPROVAL_ACTIONS = frozenset({BrowserAction.SUBMIT})
_READ_ONLY_KINDS = frozenset({action.value for action in _READ_ONLY_ACTIONS})
_EXTERNAL_EFFECT_KINDS = frozenset(
    {
        "submit",
        "account_creation",
        "create_account",
        "signup",
        "registration",
        "publication",
        "publish",
        "post",
        "purchase",
        "checkout",
        "payment",
        "send",
        "send_message",
        "delete",
        "deploy",
        "external_effect",
        "external_side_effect",
    }
)


def requires_approval(action: BrowserAction | str) -> bool:
    """Return True when *action* has an external side effect needing approval.

    Read-only actions (navigate, snapshot, extract, fill) return False.
    Submission, account creation, publication and other external effects
    return True.
    """

    if isinstance(action, BrowserAction):
        return action in _APPROVAL_ACTIONS
    if isinstance(action, str):
        kind = action.strip().lower()
        if kind in _READ_ONLY_KINDS:
            return False
        if kind in _EXTERNAL_EFFECT_KINDS:
            return True
        valid = ", ".join(sorted(_READ_ONLY_KINDS | _EXTERNAL_EFFECT_KINDS))
        raise ValueError(f"Unknown browser action {action!r}; expected one of: {valid}")
    raise TypeError("action must be a BrowserAction or string")


def _is_sensitive_field(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _SENSITIVE_FIELD_MARKERS)


def _redacted_fields(fields: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    preview: dict[str, str] = {}
    redacted: list[str] = []
    for name, value in fields.items():
        key = str(name)
        if _is_sensitive_field(key):
            preview[key] = "***REDACTED***"
            redacted.append(key)
        else:
            preview[key] = "" if value is None else str(value)
    return preview, redacted


def _request_fields(request: BrowserRequest) -> dict[str, str]:
    fields = {str(k): "" if v is None else str(v) for k, v in request.fields.items()}
    if request.ref is not None and request.text is not None:
        fields[request.ref] = request.text
    return fields


def prepare_action(
    request: BrowserRequest,
    approved: bool | str = False,
) -> dict[str, Any]:
    """Return a dry-run preview for *request*, or raise :class:`ApprovalRequired`.

    No browser is launched and no network call is made.  ``approved`` may be a
    truthy flag or an approval-record identifier; it is only consulted for
    actions that :func:`requires_approval` marks as external effects.
    """

    if not isinstance(request, BrowserRequest):
        raise TypeError("prepare_action expects a BrowserRequest")

    action = request.action
    if not isinstance(action, BrowserAction):
        action = BrowserAction(action)
    url = validate_browser_url(request.url) if request.url is not None else None
    if action is BrowserAction.NAVIGATE and url is None:
        raise ValueError("navigate requires a URL")

    needs_approval = requires_approval(action)
    approval_given = bool(approved)
    if needs_approval and not approval_given:
        raise ApprovalRequired(action, url=url)

    approval_id = request.approval_id or (
        approved if isinstance(approved, str) and approved else None
    )

    fields = _request_fields(request)
    preview_fields, redacted_fields = _redacted_fields(fields)

    if action is BrowserAction.NAVIGATE:
        description = f"Would navigate to {url}"
        side_effects: list[str] = []
        preview: dict[str, Any] = {"url": url}
    elif action is BrowserAction.SNAPSHOT:
        description = "Would capture a page snapshot of the current page"
        side_effects = []
        preview = {"url": url}
    elif action is BrowserAction.EXTRACT:
        description = "Would extract structured data from the current page"
        side_effects = []
        preview = {"url": url, "instruction": request.instruction}
    elif action is BrowserAction.FILL:
        description = (
            f"Would fill {len(fields)} form field(s) on {url or 'the current page'} "
            "without submitting"
        )
        side_effects = []
        preview = {
            "url": url,
            "fields": preview_fields,
            "redacted_fields": redacted_fields,
            "submitted": False,
        }
    else:  # BrowserAction.SUBMIT
        description = (
            f"Would submit the form on {url or 'the current page'} after owner approval"
        )
        side_effects = ["form_submission"]
        preview = {
            "url": url,
            "fields": preview_fields,
            "redacted_fields": redacted_fields,
            "submitted": False,
        }

    return {
        "schema": SCHEMA,
        "action": action.value,
        "kind": action.kind,
        "url": url,
        "dry_run": True,
        "executed": False,
        "requires_approval": needs_approval,
        "approved": approval_given,
        "approval_id": approval_id,
        "side_effects": side_effects,
        "preview": {"description": description, **preview},
        "driver_available": BROWSER_DRIVER_AVAILABLE,
        "driver": None,
        "note": (
            "Dry-run preview only. No browser driver is installed in this worker; "
            "nothing was navigated, filled, clicked or submitted."
        ),
    }
