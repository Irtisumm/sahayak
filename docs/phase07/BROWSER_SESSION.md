# Phase 7A Browser Session Contract

Date: 2026-12-19
Workstream: 1 — Browser Automation (final workstream)
Exclusive files: `apps/browser_session.py`, `tests/test_browser_session.py`,
this document. No shared file, dependency, browser process, network call or
production/Railway resource was touched.

## 1. Position in the browser stack

`apps/browser_session.py` is the containment and approval layer above
`apps/browser_runtime.py` and `apps/browser_contract.py`.

- **No duplicated detection.** Runtime probing and adapter selection stay in
  `apps/browser_runtime.py` (`probe_runtime`, `detect_runtime`,
  `create_runtime`, `validate_runtime_protocol`). The session never looks for
  Chromium, Node, Playwright, Selenium or Hermes modules/binaries.
- **Runtime input.** `create_session(owner_id, runtime=..., adapter=..., env=...)`
  either wraps an injected `BrowserRuntime` or calls
  `browser_runtime.create_runtime(env=..., adapter=...)`.
- **Deployment context.** Checkpoint v6 provides Chromium 156 + Node 20 and the
  Hermes browser toolset; that runtime is wired by the runtime/lead layer. This
  module does not launch it. When the supplied runtime is disabled/unavailable
  (`BrowserRuntimeStatus.NONE` or `UnavailableBrowserRuntime`), every live
  operation fails closed with `BrowserUnavailable` and reports an honest reason.
- **No launch in tests.** All focused tests use an in-memory `FakeRuntime`; no
  network connection, subprocess or browser launch occurs.

## 2. Session lifecycle and owner scoping

`BrowserSession`:

- `BrowserSession(runtime, owner_id=..., session_id=...)` validates the runtime
  protocol and requires a non-empty owner and session id (auto-generated
  `browser-<12 hex>` when omitted).
- `async start()` / `async stop()` are idempotent. `start()` fails closed with
  `BrowserUnavailable` when the runtime status is `NONE`; a failed start leaves
  the session stopped so a retry is possible. A failed stop keeps the session
  marked started so cleanup can be retried. `stop()` clears the tracked page.
- `async with BrowserSession(...)` starts on enter and always stops on exit,
  including on exceptions.
- Operations require `start()` and raise `BrowserRuntimeNotStarted` otherwise.
- `ensure_owner(owner_id)` raises `SessionOwnerError` (a `PermissionError`) for
  any other owner. `BrowserSessionManager` stores sessions by id and enforces
  the owner on `get`, `close` and `sessions_for`; `close_all()` and the async
  context manager clean up every session.
- `status`, `available`, `reason`, `started`, `current_page` and `current_url`
  expose lifecycle state without claiming a driver exists when it does not.

## 3. Operations

| Method | Effect | Approval |
| --- | --- | --- |
| `navigate(url)` | Validates with `browser_contract.validate_browser_url`, then delegates | None |
| `snapshot()` | Delegates and requires a string result | None |
| `click(ref)` | Requires non-empty ref, then delegates | None |
| `fill(ref, text)` | Validates via `browser_contract.prepare_action`, then delegates | None |
| `extract(instruction)` | Requires non-empty instruction and dict result | None |
| `screenshot()` | Returns `Screenshot` bytes + metadata | None |
| `preview_fill(fields, url=...)` | Dry-run only; redacts sensitive fields; never touches driver | None |
| `fill_form(fields, url=..., dry_run=True)` | Dry-run by default; `dry_run=False` fills without submitting | None |
| `submit(request, approval=...)` | Requires a matching `ApprovalRecord`, then delegates to driver `submit` | Required |
| `submit_form(fields, url=..., approval=...)` | Convenience wrapper over `submit` | Required |
| `create_account(...)`, `publish(...)`, `run_external_action(action, ...)` | Requires a matching `ApprovalRecord` for `account_creation` / `publication` / other external effects | Required |

URL validation always runs before a driver call, including for an unavailable
session (unsafe URLs raise `InvalidBrowserURLError`, safe URLs raise
`BrowserUnavailable`).

## 4. Approval records

`ApprovalRecord` is a frozen owner-scoped proof for one external action:

```python
ApprovalRecord(
    approval_id="approval-123",
    owner_id="owner-1",
    action="submit",          # or "account_creation", "publication", ...
    url="https://example.com/contact",
    note="owner approved",
)
```

- `action` must be an external-effect action recognized by
  `browser_contract.requires_approval`; read-only or unknown actions are
  rejected at construction.
- `url`, when present, must pass `validate_browser_url`.
- `BrowserSession.require_approval(action, approval, url=...)` rejects a missing
  record with `ApprovalRequired`, rejects booleans and bare token strings with
  `TypeError`, and rejects records whose owner, action or destination does not
  match with `ApprovalRequired`.
- Approval is checked before driver availability, so an unapproved submission
  is always refused as unapproved even when no driver exists.
- `submit` calls the driver with `approved=<approval_id>` only after the gate
  and URL validation pass. Account creation and publication delegate to an
  optional driver `execute_external(action, url=..., fields=..., approval=...)`
  method; if the driver lacks it, the session raises `BrowserUnavailable`
  rather than claiming execution.
- Raw sensitive form values are never placed in previews or result payloads;
  redaction comes from `browser_contract.prepare_action`.

## 5. Screenshot metadata

`async screenshot()` returns a `Screenshot` dataclass with:

- `data` — raw PNG/JPEG/GIF/WebP bytes (empty or non-bytes results are rejected)
- `mime_type` — detected from the image signature
- `byte_length`, `sha256`
- `width`, `height` (parsed from PNG IHDR or GIF header when present, else
  `None`)
- `url`, `title` — the last page successfully navigated by this session
- `captured_at` — ISO-8601 UTC timestamp ending in `Z`
- `metadata()` / `to_dict(include_data=False)` — JSON-safe metadata without
  bytes; `include_data=True` adds `data`

`async screenshot_bytes()` is a convenience returning only the bytes.

## 6. Honest unavailable behavior

With browser automation disabled (the default) or no driver present,
`create_session(owner_id)` produces a session with:

- `status == BrowserRuntimeStatus.NONE`, `available is False`, and a reason
  from `browser_runtime` / `UnavailableBrowserRuntime`;
- `start()` and all live operations raising `BrowserUnavailable`;
- `stop()` as a safe no-op;
- `preview_fill()` still returning a dry-run preview (`executed: false`,
  `driver_available: false`) without any network or process access.

## 7. Tests

Run only the focused suite:

```bash
C:\Users\ASUS OLED\projects\sahayak-phase06\.venv\Scripts\python.exe -m pytest tests/test_browser_session.py -q
```

Coverage: navigate URL validation before driver calls, lifecycle start/stop and
retry behavior, screenshot bytes and metadata, dry-run form fill and secret
redaction, submit without approval refused, booleans/token strings refused,
owner/action/URL approval mismatches, approved submit through a fake driver,
account creation/publication gating, honest unavailable behavior with no
subprocess/network access, owner-scoped manager cleanup and an AST check that
the module imports no driver/network/subprocess libraries.

## 8. Limits and remaining wiring

- This workstream ships the session contract only; wiring it into
  `apps/agent_tasks.py`, `apps/hermes_integration.py`,
  `apps/worker/handlers.py` or deployment remains lead-owned per
  `docs/phase07/INTERFACES.md` §6.
- Live execution requires a configured `BrowserRuntime` adapter implementing
  the protocol (and `submit` / `execute_external` for external effects).
- CAPTCHA, access controls and anti-abuse restrictions are never bypassed;
  authenticated sites require owner-assisted login and isolated session state.
- No real browser navigation or screenshot is claimed by this workstream's
  tests; those are verified only when a configured runtime is wired.
