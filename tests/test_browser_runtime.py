"""Tests for the browser runtime detection and guarded adapter layer.

No test installs a package, launches a browser, opens a socket or spawns a
subprocess.  Detection is exercised with explicit env mappings and patched
``importlib.util.find_spec`` / ``shutil.which`` probes.
"""

from __future__ import annotations

import ast
import inspect
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

import apps.browser_contract as browser_contract
import apps.browser_runtime as browser_runtime
from apps.browser_contract import (
    ApprovalRequired,
    BrowserAction,
    BrowserRequest,
    InvalidBrowserURLError,
)
from apps.browser_runtime import (
    BROWSER_BINARY_ENV,
    BROWSER_ENABLED_ENV,
    BROWSER_RUNTIME_ENV,
    BrowserPage,
    BrowserRuntimeNotStarted,
    BrowserRuntimeStatus,
    BrowserUnavailable,
    GuardedBrowserRuntime,
    RuntimeLifecycle,
    UnavailableBrowserRuntime,
    authorize_action,
    create_runtime,
    detect_runtime,
    probe_runtime,
    runtime_enabled,
    validate_runtime_protocol,
    validate_start_stop_contract,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _patch_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    modules: tuple[str, ...] = (),
    binaries: tuple[str, ...] = (),
) -> None:
    monkeypatch.setattr(
        browser_runtime.importlib.util,
        "find_spec",
        lambda name: object() if name in modules else None,
    )
    monkeypatch.setattr(
        browser_runtime.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in binaries else None,
    )


def _enabled_env(runtime: str) -> dict[str, str]:
    return {BROWSER_ENABLED_ENV: "true", BROWSER_RUNTIME_ENV: runtime}


class FakeRuntime:
    """In-memory adapter used to exercise the guarded wrapper only."""

    def __init__(self, status: BrowserRuntimeStatus = BrowserRuntimeStatus.BROWSER_USE) -> None:
        self._status = status
        self.calls: list[tuple[Any, ...]] = []
        self.start_error: Exception | None = None
        self.stop_error: Exception | None = None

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
        return BrowserPage(url=url, title="Example", status=200)

    async def snapshot(self) -> str:
        self.calls.append(("snapshot",))
        return "<page/>"

    async def click(self, ref: str) -> None:
        self.calls.append(("click", ref))

    async def fill(self, ref: str, text: str) -> None:
        self.calls.append(("fill", ref, text))

    async def extract(self, instruction: str) -> dict[str, Any]:
        self.calls.append(("extract", instruction))
        return {"items": []}

    async def screenshot(self) -> bytes:
        self.calls.append(("screenshot",))
        return b"\x89PNG\r\n"

    async def submit(
        self, request: BrowserRequest, approved: bool | str = False
    ) -> dict[str, Any]:
        self.calls.append(("submit", request.kind, approved))
        return {"executed": True, "approval_id": request.approval_id}


# ---------------------------------------------------------------------------
# Status enum and disabled-by-default behavior
# ---------------------------------------------------------------------------


def test_status_enum_values() -> None:
    assert BrowserRuntimeStatus.NATIVE_HERMES.value == "native_hermes"
    assert BrowserRuntimeStatus.BROWSER_USE.value == "browser_use"
    assert BrowserRuntimeStatus.NONE.value == "none"


def test_default_is_disabled_even_when_driver_and_binary_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(BROWSER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(BROWSER_RUNTIME_ENV, raising=False)
    _patch_probes(
        monkeypatch,
        modules=("browser_harness", "browser_use"),
        binaries=("chromium",),
    )
    probe = probe_runtime()
    assert probe.status is BrowserRuntimeStatus.NONE
    assert probe.enabled is False
    assert probe.available is False
    assert "disabled" in probe.reason
    assert detect_runtime() is BrowserRuntimeStatus.NONE
    assert runtime_enabled() is False


@pytest.mark.parametrize("flag", ["", "0", "false", "no", "off", "enabled"])
def test_non_truthy_master_switch_never_enables(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    _patch_probes(
        monkeypatch,
        modules=("browser_harness", "browser_use"),
        binaries=("chromium",),
    )
    env = {BROWSER_ENABLED_ENV: flag, BROWSER_RUNTIME_ENV: "browser_use"}
    assert detect_runtime(env) is BrowserRuntimeStatus.NONE
    assert runtime_enabled(env) is False


@pytest.mark.parametrize("runtime", ["", "none", "auto", "playwright", "browser-use"])
def test_enabled_without_explicit_valid_runtime_stays_none(
    monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    _patch_probes(
        monkeypatch,
        modules=("browser_harness", "browser_use"),
        binaries=("chromium",),
    )
    env = {BROWSER_ENABLED_ENV: "true", BROWSER_RUNTIME_ENV: runtime}
    probe = probe_runtime(env)
    assert probe.status is BrowserRuntimeStatus.NONE
    assert probe.enabled is True
    assert "must explicitly be" in probe.reason
    assert detect_runtime(env) is BrowserRuntimeStatus.NONE
    assert runtime_enabled(env) is False


# ---------------------------------------------------------------------------
# Detection honesty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runtime", "module", "binary"),
    [
        ("browser_use", "browser_use", "chromium"),
        ("native_hermes", "browser_harness", "chromium"),
    ],
)
def test_reports_runtime_only_when_module_and_binary_both_exist(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    module: str,
    binary: str,
) -> None:
    _patch_probes(monkeypatch, modules=(module,), binaries=(binary,))
    probe = probe_runtime(_enabled_env(runtime))
    assert probe.status is BrowserRuntimeStatus(runtime)
    assert probe.enabled is True
    assert probe.driver_module == module
    assert probe.driver_module_found is True
    assert probe.browser_binary == f"/usr/bin/{binary}"
    assert "detected" in probe.reason
    assert detect_runtime(_enabled_env(runtime)) is BrowserRuntimeStatus(runtime)


@pytest.mark.parametrize(
    ("runtime", "module", "binary"),
    [
        ("browser_use", "browser_use", "chromium"),
        ("native_hermes", "browser_harness", "chromium"),
    ],
)
def test_missing_module_never_claims_driver(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    module: str,
    binary: str,
) -> None:
    _patch_probes(monkeypatch, modules=(), binaries=(binary,))
    probe = probe_runtime(_enabled_env(runtime))
    assert probe.status is BrowserRuntimeStatus.NONE
    assert probe.driver_module == module
    assert probe.driver_module_found is False
    assert "not importable" in probe.reason
    assert detect_runtime(_enabled_env(runtime)) is BrowserRuntimeStatus.NONE


@pytest.mark.parametrize(
    ("runtime", "module", "binary"),
    [
        ("browser_use", "browser_use", "chromium"),
        ("native_hermes", "browser_harness", "chromium"),
    ],
)
def test_missing_browser_binary_never_claims_driver(
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    module: str,
    binary: str,
) -> None:
    _patch_probes(monkeypatch, modules=(module,), binaries=())
    probe = probe_runtime(_enabled_env(runtime))
    assert probe.status is BrowserRuntimeStatus.NONE
    assert probe.driver_module_found is True
    assert probe.browser_binary is None
    assert "no browser binary" in probe.reason
    assert detect_runtime(_enabled_env(runtime)) is BrowserRuntimeStatus.NONE


def test_find_spec_exception_is_treated_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_find_spec(name: str) -> object:
        raise ValueError("malformed module name")

    monkeypatch.setattr(browser_runtime.importlib.util, "find_spec", broken_find_spec)
    monkeypatch.setattr(browser_runtime.shutil, "which", lambda name: "/usr/bin/chromium")
    assert detect_runtime(_enabled_env("browser_use")) is BrowserRuntimeStatus.NONE


def test_explicit_binary_path_is_used_and_must_exist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_probes(monkeypatch, modules=("browser_use",), binaries=())
    binary = tmp_path / "chromium"
    binary.write_bytes(b"")
    env = {**_enabled_env("browser_use"), BROWSER_BINARY_ENV: str(binary)}
    probe = probe_runtime(env)
    assert probe.status is BrowserRuntimeStatus.BROWSER_USE
    assert probe.browser_binary == str(binary)

    # An explicit but missing path fails closed, even if PATH has a browser.
    monkeypatch.setattr(browser_runtime.shutil, "which", lambda name: "/usr/bin/chromium")
    missing_env = {
        **_enabled_env("browser_use"),
        BROWSER_BINARY_ENV: str(tmp_path / "missing-chromium"),
    }
    assert detect_runtime(missing_env) is BrowserRuntimeStatus.NONE


def test_truthy_flag_aliases_work(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_probes(monkeypatch, modules=("browser_use",), binaries=("chromium",))
    for flag in ("1", "true", "TRUE", "yes", "on"):
        env = {BROWSER_ENABLED_ENV: flag, BROWSER_RUNTIME_ENV: "browser_use"}
        assert detect_runtime(env) is BrowserRuntimeStatus.BROWSER_USE
        assert runtime_enabled(env) is True


# ---------------------------------------------------------------------------
# Unavailable runtime and create_runtime
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unavailable_runtime_fails_closed_for_every_operation() -> None:
    runtime = UnavailableBrowserRuntime("no driver")
    assert runtime.status is BrowserRuntimeStatus.NONE
    assert runtime.started is False
    # Both validators return None on success and raise on contract violations.
    validate_runtime_protocol(runtime)

    await runtime.stop()  # idempotent no-op
    await runtime.stop()
    with pytest.raises(BrowserUnavailable, match="no driver"):
        await runtime.start()
    with pytest.raises(BrowserUnavailable):
        await runtime.navigate("https://example.com")
    with pytest.raises(BrowserUnavailable):
        await runtime.snapshot()
    with pytest.raises(BrowserUnavailable):
        await runtime.click("#submit")
    with pytest.raises(BrowserUnavailable):
        await runtime.fill("#email", "owner@example.com")
    with pytest.raises(BrowserUnavailable):
        await runtime.extract("list prices")
    with pytest.raises(BrowserUnavailable):
        await runtime.screenshot()


@pytest.mark.asyncio
async def test_unavailable_runtime_still_rejects_unsafe_url() -> None:
    runtime = UnavailableBrowserRuntime("no driver")
    with pytest.raises(InvalidBrowserURLError):
        await runtime.navigate("http://127.0.0.1/")
    with pytest.raises(InvalidBrowserURLError):
        await runtime.navigate("file:///etc/passwd")


@pytest.mark.asyncio
async def test_unavailable_runtime_context_manager_raises_on_enter() -> None:
    runtime = UnavailableBrowserRuntime("no driver")
    with pytest.raises(BrowserUnavailable):
        async with runtime:
            pass


def test_create_runtime_defaults_to_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BROWSER_ENABLED_ENV, raising=False)
    monkeypatch.delenv(BROWSER_RUNTIME_ENV, raising=False)
    _patch_probes(
        monkeypatch,
        modules=("browser_harness", "browser_use"),
        binaries=("chromium",),
    )
    runtime = create_runtime()
    assert isinstance(runtime, UnavailableBrowserRuntime)
    assert runtime.status is BrowserRuntimeStatus.NONE
    assert "disabled" in runtime.reason


def test_create_runtime_detected_without_adapter_is_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_probes(monkeypatch, modules=("browser_use",), binaries=("chromium",))
    with pytest.raises(BrowserUnavailable, match="no execution adapter"):
        create_runtime(env=_enabled_env("browser_use"))


def test_create_runtime_wraps_valid_adapter_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_probes(monkeypatch, modules=("browser_use",), binaries=("chromium",))
    adapter = FakeRuntime(BrowserRuntimeStatus.BROWSER_USE)
    runtime = create_runtime(env=_enabled_env("browser_use"), adapter=adapter)
    assert isinstance(runtime, GuardedBrowserRuntime)
    assert runtime.status is BrowserRuntimeStatus.BROWSER_USE

    wrong = FakeRuntime(BrowserRuntimeStatus.NATIVE_HERMES)
    with pytest.raises(TypeError, match="must match"):
        create_runtime(env=_enabled_env("browser_use"), adapter=wrong)


# ---------------------------------------------------------------------------
# Protocol and lifecycle contract
# ---------------------------------------------------------------------------


def test_protocol_validation_accepts_complete_async_runtime() -> None:
    runtime = FakeRuntime()
    # Both validators return None on success and raise on contract violations.
    validate_runtime_protocol(runtime)
    validate_start_stop_contract(runtime)


def test_protocol_validation_rejects_missing_or_wrong_members() -> None:
    class MissingSnapshot:
        status = BrowserRuntimeStatus.BROWSER_USE

        async def start(self) -> None: ...
        async def stop(self) -> None: ...
        async def navigate(self, url: str) -> BrowserPage:
            raise NotImplementedError
        async def click(self, ref: str) -> None: ...
        async def fill(self, ref: str, text: str) -> None: ...
        async def extract(self, instruction: str) -> dict[str, Any]:
            raise NotImplementedError
        async def screenshot(self) -> bytes:
            raise NotImplementedError

    class SyncNavigate(FakeRuntime):
        def navigate(self, url: str) -> BrowserPage:  # type: ignore[override]
            return BrowserPage(url=url)

    class BadStatus(FakeRuntime):
        status = "browser_use"  # type: ignore[assignment]

    class SyncStart(FakeRuntime):
        def start(self) -> None:  # type: ignore[override]
            return None

    with pytest.raises(TypeError, match="snapshot"):
        validate_runtime_protocol(MissingSnapshot())
    with pytest.raises(TypeError, match="navigate must be an async"):
        validate_runtime_protocol(SyncNavigate())
    with pytest.raises(TypeError, match="BrowserRuntimeStatus"):
        validate_runtime_protocol(BadStatus())
    with pytest.raises(TypeError, match="start must be an async"):
        validate_start_stop_contract(SyncStart())
    with pytest.raises(TypeError, match="must not be None"):
        validate_runtime_protocol(None)
    with pytest.raises(TypeError, match="must not be None"):
        validate_start_stop_contract(None)


def test_runtime_lifecycle_state_machine() -> None:
    lifecycle = RuntimeLifecycle()
    assert lifecycle.started is False
    with pytest.raises(BrowserRuntimeNotStarted):
        lifecycle.require_started("snapshot")
    lifecycle.mark_started()
    assert lifecycle.started is True
    lifecycle.require_started("snapshot")
    lifecycle.mark_stopped()
    assert lifecycle.started is False
    with pytest.raises(BrowserRuntimeNotStarted):
        lifecycle.require_started("snapshot")


@pytest.mark.asyncio
async def test_guarded_lifecycle_start_stop_contract() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    assert guarded.started is False
    with pytest.raises(BrowserRuntimeNotStarted):
        await guarded.snapshot()
    assert inner.calls == []

    await guarded.start()
    await guarded.start()  # idempotent
    assert guarded.started is True
    assert inner.calls.count(("start",)) == 1

    await guarded.snapshot()
    await guarded.click("#button")
    await guarded.fill("#email", "owner@example.com")
    assert await guarded.extract("list prices") == {"items": []}
    assert await guarded.screenshot() == b"\x89PNG\r\n"

    await guarded.stop()
    await guarded.stop()  # idempotent
    assert guarded.started is False
    assert inner.calls.count(("stop",)) == 1
    with pytest.raises(BrowserRuntimeNotStarted):
        await guarded.snapshot()


@pytest.mark.asyncio
async def test_guarded_start_failure_leaves_runtime_stopped() -> None:
    inner = FakeRuntime()
    inner.start_error = RuntimeError("launch failed")
    guarded = GuardedBrowserRuntime(inner)
    with pytest.raises(RuntimeError, match="launch failed"):
        await guarded.start()
    assert guarded.started is False
    with pytest.raises(BrowserRuntimeNotStarted):
        await guarded.snapshot()
    # A later retry is allowed and succeeds.
    inner.start_error = None
    await guarded.start()
    assert guarded.started is True


@pytest.mark.asyncio
async def test_guarded_stop_failure_keeps_started_state_for_retry() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    inner.stop_error = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="close failed"):
        await guarded.stop()
    assert guarded.started is True
    inner.stop_error = None
    await guarded.stop()
    assert guarded.started is False


@pytest.mark.asyncio
async def test_guarded_context_manager_starts_and_stops() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    async with guarded as entered:
        assert entered is guarded
        assert guarded.started is True
        assert await guarded.snapshot() == "<page/>"
    assert guarded.started is False
    assert ("start",) in inner.calls and ("stop",) in inner.calls


# ---------------------------------------------------------------------------
# URL and approval gating reuse
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
        "http://example.com\\@evil.example/",
        "http:///nohost",
    ],
)
@pytest.mark.asyncio
async def test_guarded_navigate_rejects_unsafe_url_before_driver(
    url: str,
) -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    with pytest.raises(InvalidBrowserURLError):
        await guarded.navigate(url)
    # Even after start, unsafe URLs never reach the driver.
    await guarded.start()
    with pytest.raises(InvalidBrowserURLError):
        await guarded.navigate(url)
    assert not any(call[0] == "navigate" for call in inner.calls)


@pytest.mark.asyncio
async def test_guarded_navigate_passes_validated_public_url_to_driver() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    page = await guarded.navigate("https://example.com/products?q=1")
    assert page.url == "https://example.com/products?q=1"
    assert ("navigate", "https://example.com/products?q=1") in inner.calls


@pytest.mark.asyncio
async def test_guarded_operations_reject_empty_refs_and_instructions() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    with pytest.raises(ValueError):
        await guarded.click("")
    with pytest.raises(ValueError):
        await guarded.fill("   ", "value")
    with pytest.raises(TypeError):
        await guarded.fill("#email", 123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await guarded.extract("")
    assert not any(call[0] in ("click", "fill", "extract") for call in inner.calls)


@pytest.mark.asyncio
async def test_guarded_submit_requires_approval_before_driver_call() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com", "message": "hello"},
    )
    with pytest.raises(ApprovalRequired):
        await guarded.submit(request)
    assert not any(call[0] == "submit" for call in inner.calls)

    result = await guarded.submit(request, approved="approval-123")
    assert result == {"executed": True, "approval_id": None}
    assert ("submit", "submit", "approval-123") in inner.calls


@pytest.mark.asyncio
async def test_guarded_submit_validates_url_even_when_approved() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    request = BrowserRequest(
        action=BrowserAction.SUBMIT,
        url="http://127.0.0.1/admin",
        fields={"x": "1"},
    )
    with pytest.raises(InvalidBrowserURLError):
        await guarded.submit(request, approved=True)
    assert not any(call[0] == "submit" for call in inner.calls)


@pytest.mark.asyncio
async def test_guarded_submit_rejects_non_submit_and_missing_driver_submit() -> None:
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    with pytest.raises(ValueError, match="requires a submit action"):
        await guarded.submit(
            BrowserRequest(action=BrowserAction.NAVIGATE, url="https://example.com"),
            approved=True,
        )

    class NoSubmit(FakeRuntime):
        submit = None  # type: ignore[assignment]

    guarded_no_submit = GuardedBrowserRuntime(NoSubmit())
    await guarded_no_submit.start()
    with pytest.raises(BrowserUnavailable, match="does not implement submit"):
        await guarded_no_submit.submit(
            BrowserRequest(action=BrowserAction.SUBMIT, url="https://example.com"),
            approved=True,
        )


def test_authorize_action_reuses_dry_run_contract() -> None:
    preview = authorize_action(
        BrowserRequest(
            action=BrowserAction.FILL,
            url="https://example.com/form",
            fields={"email": "owner@example.com", "password": "secret"},
        )
    )
    assert preview["schema"] == "sahayak.phase07.browser_action.v1"
    assert preview["dry_run"] is True
    assert preview["executed"] is False
    assert preview["requires_approval"] is False
    assert preview["preview"]["fields"]["password"] == "***REDACTED***"
    assert "secret" not in repr(preview)

    with pytest.raises(ApprovalRequired):
        authorize_action(
            BrowserRequest(action=BrowserAction.SUBMIT, url="https://example.com/form")
        )
    with pytest.raises(InvalidBrowserURLError):
        authorize_action(
            BrowserRequest(action=BrowserAction.NAVIGATE, url="file:///etc/passwd")
        )
    with pytest.raises(TypeError):
        authorize_action("not a request")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_guarded_runtime_calls_contract_gate_for_fill_and_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, bool | str]] = []
    original = browser_contract.prepare_action

    def spy(request: BrowserRequest, approved: bool | str = False) -> dict[str, Any]:
        seen.append((request.kind, approved))
        return original(request, approved=approved)

    monkeypatch.setattr(browser_contract, "prepare_action", spy)
    inner = FakeRuntime()
    guarded = GuardedBrowserRuntime(inner)
    await guarded.start()
    await guarded.fill("#email", "owner@example.com")
    await guarded.submit(
        BrowserRequest(action=BrowserAction.SUBMIT, url="https://example.com/form"),
        approved="approval-9",
    )
    assert seen == [("fill", False), ("submit", "approval-9")]


# ---------------------------------------------------------------------------
# No subprocess / network / driver imports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_subprocess_or_network_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unavailable browser runtime must not touch processes/network")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "call", boom)
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(browser_runtime.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(browser_runtime.shutil, "which", lambda name: None)

    env = _enabled_env("browser_use")
    assert probe_runtime(env).status is BrowserRuntimeStatus.NONE
    assert detect_runtime(env) is BrowserRuntimeStatus.NONE
    runtime = create_runtime(env=env)
    assert runtime.status is BrowserRuntimeStatus.NONE
    await runtime.stop()
    with pytest.raises(BrowserUnavailable):
        await runtime.start()
    with pytest.raises(BrowserUnavailable):
        await runtime.navigate("https://example.com")
    with pytest.raises(BrowserUnavailable):
        await runtime.snapshot()
    with pytest.raises(BrowserUnavailable):
        await runtime.click("#x")
    with pytest.raises(BrowserUnavailable):
        await runtime.fill("#x", "y")
    with pytest.raises(BrowserUnavailable):
        await runtime.extract("anything")
    with pytest.raises(BrowserUnavailable):
        await runtime.screenshot()


def test_module_has_no_subprocess_network_or_driver_imports() -> None:
    source_path = Path(inspect.getfile(browser_runtime))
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


def test_detection_does_not_import_driver_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """find_spec is used for detection; the driver module is never executed."""

    called: list[str] = []

    def fake_find_spec(name: str) -> object:
        called.append(name)
        return object() if name == "browser_use" else None

    monkeypatch.setattr(browser_runtime.importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(browser_runtime.shutil, "which", lambda name: "/usr/bin/chromium")
    assert detect_runtime(_enabled_env("browser_use")) is BrowserRuntimeStatus.BROWSER_USE
    assert called == ["browser_use"]
