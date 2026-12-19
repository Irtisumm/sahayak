"""Browser runtime detection and adapter layer for Phase 7A.

The module is deliberately inert:

* It never installs packages, launches a browser, opens a socket or spawns a
  subprocess.
* It is **disabled by default** and only reports a runtime when explicitly
  configured with ``SAHAYAK_BROWSER_ENABLED=true`` and
  ``SAHAYAK_BROWSER_RUNTIME`` set to ``native_hermes`` or ``browser_use``.
* Detection looks only for an importable driver module and an existing browser
  binary; when either is missing it reports :attr:`BrowserRuntimeStatus.NONE`
  rather than claiming a driver exists.
* All URL and approval policy is reused from :mod:`apps.browser_contract`.

Actual execution adapters are intentionally not wired here: the current worker
image has no contained browser runtime.  A lead-provided adapter can be wrapped
by :class:`GuardedBrowserRuntime`, which enforces URL validation, approval
gating and the start/stop lifecycle contract before delegating to the driver.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from apps import browser_contract
from apps.browser_contract import BrowserAction, BrowserRequest

SCHEMA = "sahayak.phase07.browser_runtime.v1"

#: Master switch.  The module is disabled unless this is set to a truthy value.
BROWSER_ENABLED_ENV = "SAHAYAK_BROWSER_ENABLED"
#: Explicit runtime selection: ``native_hermes``, ``browser_use`` or ``none``.
BROWSER_RUNTIME_ENV = "SAHAYAK_BROWSER_RUNTIME"
#: Optional absolute path to a Chromium/Chrome/Lightpanda binary.
BROWSER_BINARY_ENV = "SAHAYAK_BROWSER_BINARY"

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})

#: Binaries that can back a local contained browser.  Order is preference only.
_BROWSER_BINARY_NAMES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
    "msedge",
    "lightpanda",
)


class BrowserRuntimeStatus(StrEnum):
    """Which supported browser runtime, if any, is available."""

    NATIVE_HERMES = "native_hermes"
    BROWSER_USE = "browser_use"
    NONE = "none"


#: Python modules that prove each runtime's driver is present.
_DRIVER_MODULES: dict[BrowserRuntimeStatus, str] = {
    BrowserRuntimeStatus.NATIVE_HERMES: "browser_harness",
    BrowserRuntimeStatus.BROWSER_USE: "browser_use",
}


class BrowserRuntimeError(RuntimeError):
    """Base error for the browser runtime adapter layer."""


class BrowserUnavailable(BrowserRuntimeError):
    """Raised when the browser runtime is disabled or no driver is installed."""


class BrowserRuntimeNotStarted(BrowserRuntimeError):
    """Raised when an operation is attempted before ``start()``."""


@dataclass(frozen=True, slots=True)
class RuntimeProbe:
    """Honest result of inspecting configuration, imports and binaries.

    ``status`` is the only availability signal; ``reason`` explains why a
    configured runtime is still unavailable without leaking secrets.
    """

    status: BrowserRuntimeStatus
    enabled: bool
    requested: str | None
    driver_module: str | None
    driver_module_found: bool
    browser_binary: str | None
    reason: str

    @property
    def available(self) -> bool:
        return self.status is not BrowserRuntimeStatus.NONE


@dataclass(frozen=True, slots=True)
class BrowserPage:
    """Minimal result of :meth:`BrowserRuntime.navigate`."""

    url: str
    title: str = ""
    status: int | None = None


@runtime_checkable
class BrowserRuntime(Protocol):
    """Contract every contained browser driver adapter must satisfy.

    Implementations must not report a non-``NONE`` status unless their driver
    is actually installed.  Operations require :meth:`start`; :meth:`stop`
    releases the browser and must be safe to call repeatedly.
    """

    @property
    def status(self) -> BrowserRuntimeStatus: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def navigate(self, url: str) -> BrowserPage: ...

    async def snapshot(self) -> str: ...

    async def click(self, ref: str) -> None: ...

    async def fill(self, ref: str, text: str) -> None: ...

    async def extract(self, instruction: str) -> dict[str, Any]: ...

    async def screenshot(self) -> bytes: ...


_REQUIRED_METHODS = (
    "start",
    "stop",
    "navigate",
    "snapshot",
    "click",
    "fill",
    "extract",
    "screenshot",
)


class RuntimeLifecycle:
    """Small state machine shared by adapters and the guarded wrapper."""

    def __init__(self) -> None:
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    def mark_started(self) -> None:
        self._started = True

    def mark_stopped(self) -> None:
        self._started = False

    def require_started(self, operation: str) -> None:
        if not self._started:
            raise BrowserRuntimeNotStarted(
                f"BrowserRuntime.{operation} requires start() before use"
            )


def validate_start_stop_contract(runtime: object) -> None:
    """Validate the async ``start()`` / ``stop()`` lifecycle signatures."""

    if runtime is None:
        raise TypeError("BrowserRuntime must not be None")
    for name in ("start", "stop"):
        method = getattr(runtime, name, None)
        if method is None or not callable(method):
            raise TypeError(f"BrowserRuntime.{name} must be a callable method")
        if not inspect.iscoroutinefunction(method):
            raise TypeError(f"BrowserRuntime.{name} must be an async coroutine function")


def validate_runtime_protocol(runtime: object) -> None:
    """Raise :class:`TypeError` when *runtime* does not satisfy the contract."""

    if runtime is None:
        raise TypeError("BrowserRuntime must not be None")
    status = getattr(runtime, "status", None)
    if not isinstance(status, BrowserRuntimeStatus):
        raise TypeError(
            "BrowserRuntime.status must be a BrowserRuntimeStatus "
            f"(got {type(status).__name__})"
        )
    validate_start_stop_contract(runtime)
    for name in _REQUIRED_METHODS:
        if name in ("start", "stop"):
            continue
        method = getattr(runtime, name, None)
        if method is None or not callable(method):
            raise TypeError(f"BrowserRuntime.{name} must be a callable method")
        if not inspect.iscoroutinefunction(method):
            raise TypeError(
                f"BrowserRuntime.{name} must be an async coroutine function"
            )


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY_VALUES


def _env_map(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _module_available(module_name: str) -> bool:
    """Check importability without installing or importing the driver module."""

    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _find_browser_binary(env: Mapping[str, str]) -> str | None:
    """Return a configured binary path or a binary found on ``PATH``.

    An explicit ``SAHAYAK_BROWSER_BINARY`` always wins and must point to an
    existing file; an invalid explicit path fails closed instead of falling
    back to an unrelated binary.
    """

    configured = (env.get(BROWSER_BINARY_ENV) or "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path) if path.is_file() else None
    for name in _BROWSER_BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def probe_runtime(env: Mapping[str, str] | None = None) -> RuntimeProbe:
    """Inspect configuration, imports and binaries; never install or launch."""

    env_map = _env_map(env)
    enabled = _truthy(env_map.get(BROWSER_ENABLED_ENV, ""))
    raw_requested = (env_map.get(BROWSER_RUNTIME_ENV) or "").strip().lower()
    requested = raw_requested or None

    if not enabled:
        return RuntimeProbe(
            status=BrowserRuntimeStatus.NONE,
            enabled=False,
            requested=requested,
            driver_module=None,
            driver_module_found=False,
            browser_binary=None,
            reason=(
                "disabled: set "
                f"{BROWSER_ENABLED_ENV}=true and {BROWSER_RUNTIME_ENV} to "
                "'native_hermes' or 'browser_use'"
            ),
        )

    if requested not in (
        BrowserRuntimeStatus.NATIVE_HERMES.value,
        BrowserRuntimeStatus.BROWSER_USE.value,
    ):
        return RuntimeProbe(
            status=BrowserRuntimeStatus.NONE,
            enabled=True,
            requested=requested,
            driver_module=None,
            driver_module_found=False,
            browser_binary=None,
            reason=(
                f"disabled: {BROWSER_RUNTIME_ENV} must explicitly be "
                "'native_hermes' or 'browser_use'"
            ),
        )

    status = BrowserRuntimeStatus(requested)
    module_name = _DRIVER_MODULES[status]
    module_found = _module_available(module_name)
    binary = _find_browser_binary(env_map)

    if not module_found:
        return RuntimeProbe(
            status=BrowserRuntimeStatus.NONE,
            enabled=True,
            requested=requested,
            driver_module=module_name,
            driver_module_found=False,
            browser_binary=binary,
            reason=(
                f"{requested} unavailable: Python module {module_name!r} is not "
                "importable; this module never installs packages"
            ),
        )
    if binary is None:
        return RuntimeProbe(
            status=BrowserRuntimeStatus.NONE,
            enabled=True,
            requested=requested,
            driver_module=module_name,
            driver_module_found=True,
            browser_binary=None,
            reason=(
                f"{requested} unavailable: no browser binary found; set "
                f"{BROWSER_BINARY_ENV} or install Chromium in the worker image"
            ),
        )

    return RuntimeProbe(
        status=status,
        enabled=True,
        requested=requested,
        driver_module=module_name,
        driver_module_found=True,
        browser_binary=binary,
        reason=(
            f"{requested} detected: module {module_name!r} is importable and a "
            "browser binary exists; no browser was launched"
        ),
    )


def detect_runtime(env: Mapping[str, str] | None = None) -> BrowserRuntimeStatus:
    """Return the honestly detected runtime status (disabled unless configured)."""

    return probe_runtime(env).status


def runtime_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when the master switch and a valid selection are set."""

    env_map = _env_map(env)
    requested = (env_map.get(BROWSER_RUNTIME_ENV) or "").strip().lower()
    return _truthy(env_map.get(BROWSER_ENABLED_ENV, "")) and requested in (
        BrowserRuntimeStatus.NATIVE_HERMES.value,
        BrowserRuntimeStatus.BROWSER_USE.value,
    )


def authorize_action(
    request: BrowserRequest,
    approved: bool | str = False,
) -> dict[str, Any]:
    """Reuse ``browser_contract.prepare_action`` for URL and approval gating.

    This is a pure dry-run check: it validates the URL, redacts sensitive form
    fields and raises :class:`apps.browser_contract.ApprovalRequired` for
    external effects without approval.  It executes nothing.
    """

    if not isinstance(request, BrowserRequest):
        raise TypeError("authorize_action expects a BrowserRequest")
    return browser_contract.prepare_action(request, approved=approved)


def _require_non_empty(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


class UnavailableBrowserRuntime:
    """Honest runtime returned when browser automation is disabled/unavailable.

    Every operation fails closed with :class:`BrowserUnavailable`; no process,
    socket or driver module is touched.  ``stop()`` is a safe no-op.
    """

    def __init__(
        self,
        reason: str | None = None,
        *,
        status: BrowserRuntimeStatus = BrowserRuntimeStatus.NONE,
    ) -> None:
        self._status = status
        self._reason = reason or (
            "Browser runtime is disabled or no supported driver is installed."
        )

    @property
    def status(self) -> BrowserRuntimeStatus:
        return self._status

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def started(self) -> bool:
        return False

    async def start(self) -> None:
        raise BrowserUnavailable(self._reason)

    async def stop(self) -> None:
        return None

    async def __aenter__(self) -> UnavailableBrowserRuntime:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.stop()

    def _unavailable(self, operation: str) -> BrowserUnavailable:
        return BrowserUnavailable(f"{operation} unavailable: {self._reason}")

    async def navigate(self, url: str) -> BrowserPage:
        browser_contract.validate_browser_url(url)
        raise self._unavailable("navigate")

    async def snapshot(self) -> str:
        raise self._unavailable("snapshot")

    async def click(self, ref: str) -> None:
        _require_non_empty(ref, "ref")
        raise self._unavailable("click")

    async def fill(self, ref: str, text: str) -> None:
        _require_non_empty(ref, "ref")
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        browser_contract.prepare_action(
            BrowserRequest(action=BrowserAction.FILL, ref=ref, text=text)
        )
        raise self._unavailable("fill")

    async def extract(self, instruction: str) -> dict[str, Any]:
        _require_non_empty(instruction, "instruction")
        raise self._unavailable("extract")

    async def screenshot(self) -> bytes:
        raise self._unavailable("screenshot")


class GuardedBrowserRuntime:
    """Adapter wrapper enforcing URL, approval and lifecycle contracts.

    It validates and gates every call before delegating to the wrapped driver.
    Sensitive form data is never logged or placed in previews by this wrapper.
    """

    def __init__(self, inner: BrowserRuntime) -> None:
        validate_runtime_protocol(inner)
        self._inner = inner
        self._lifecycle = RuntimeLifecycle()

    @property
    def status(self) -> BrowserRuntimeStatus:
        return self._inner.status

    @property
    def started(self) -> bool:
        return self._lifecycle.started

    async def start(self) -> None:
        if self._lifecycle.started:
            return
        await self._inner.start()
        self._lifecycle.mark_started()

    async def stop(self) -> None:
        if not self._lifecycle.started:
            return
        await self._inner.stop()
        self._lifecycle.mark_stopped()

    async def __aenter__(self) -> GuardedBrowserRuntime:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.stop()

    async def navigate(self, url: str) -> BrowserPage:
        validated = browser_contract.validate_browser_url(url)
        self._lifecycle.require_started("navigate")
        return await self._inner.navigate(validated)

    async def snapshot(self) -> str:
        self._lifecycle.require_started("snapshot")
        return await self._inner.snapshot()

    async def click(self, ref: str) -> None:
        _require_non_empty(ref, "ref")
        self._lifecycle.require_started("click")
        await self._inner.click(ref)

    async def fill(self, ref: str, text: str) -> None:
        _require_non_empty(ref, "ref")
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        # Read-only fill: reuse the contract preview validation (never submits).
        authorize_action(BrowserRequest(action=BrowserAction.FILL, ref=ref, text=text))
        self._lifecycle.require_started("fill")
        await self._inner.fill(ref, text)

    async def extract(self, instruction: str) -> dict[str, Any]:
        _require_non_empty(instruction, "instruction")
        self._lifecycle.require_started("extract")
        return await self._inner.extract(instruction)

    async def screenshot(self) -> bytes:
        self._lifecycle.require_started("screenshot")
        return await self._inner.screenshot()

    async def submit(
        self,
        request: BrowserRequest,
        approved: bool | str = False,
    ) -> dict[str, Any]:
        """Approval-gated submission delegated to a driver that implements it.

        ``browser_contract.prepare_action`` runs first and raises
        :class:`apps.browser_contract.ApprovalRequired` for an unapproved
        external effect, so the driver is never called without a valid gate.
        """

        preview = authorize_action(request, approved=approved)
        if preview.get("action") != BrowserAction.SUBMIT.value:
            raise ValueError("GuardedBrowserRuntime.submit requires a submit action")
        self._lifecycle.require_started("submit")
        inner_submit = getattr(self._inner, "submit", None)
        if inner_submit is None or not callable(inner_submit):
            raise BrowserUnavailable(
                "configured browser driver does not implement submit"
            )
        result = await inner_submit(request, approved=approved)
        if not isinstance(result, dict):
            raise TypeError("driver submit must return a dict")
        return result


def create_runtime(
    *,
    env: Mapping[str, str] | None = None,
    adapter: BrowserRuntime | None = None,
) -> BrowserRuntime:
    """Build the guarded runtime or a fail-closed unavailable runtime.

    With the default configuration this always returns
    :class:`UnavailableBrowserRuntime`.  If a driver is detected but no
    execution adapter is supplied, it raises :class:`BrowserUnavailable`
    rather than pretending a browser can be driven.
    """

    probe = probe_runtime(env)
    if probe.status is BrowserRuntimeStatus.NONE:
        return UnavailableBrowserRuntime(probe.reason)
    if adapter is None:
        raise BrowserUnavailable(
            f"{probe.status.value} driver detected but no execution adapter is "
            "wired in this module; no browser was launched"
        )
    validate_runtime_protocol(adapter)
    if adapter.status is not probe.status:
        raise TypeError(
            "adapter.status must match the detected runtime "
            f"({adapter.status.value!r} != {probe.status.value!r})"
        )
    return GuardedBrowserRuntime(adapter)


__all__ = [
    "BROWSER_BINARY_ENV",
    "BROWSER_ENABLED_ENV",
    "BROWSER_RUNTIME_ENV",
    "SCHEMA",
    "BrowserPage",
    "BrowserRuntime",
    "BrowserRuntimeError",
    "BrowserRuntimeNotStarted",
    "BrowserRuntimeStatus",
    "BrowserUnavailable",
    "GuardedBrowserRuntime",
    "RuntimeLifecycle",
    "RuntimeProbe",
    "UnavailableBrowserRuntime",
    "authorize_action",
    "create_runtime",
    "detect_runtime",
    "probe_runtime",
    "runtime_enabled",
    "validate_runtime_protocol",
    "validate_start_stop_contract",
]
