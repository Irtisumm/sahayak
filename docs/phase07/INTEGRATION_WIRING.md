# Phase 7A integration wiring

Date: 2026-12-19
Workstream: 5 — Hermes and Context Integration
Exclusive deliverables: `apps/phase7_integration.py`,
`tests/test_phase7_integration.py`, this document. No shared file was edited.

## What the adapter provides

`apps/phase7_integration.py` is a thin, offline-safe adapter the lead can wire
into `apps/hermes_integration.py` and task execution without changing existing
chat/tool behavior.

### 1. Route mapping

`map_route(...)` / `Phase7Integration.map_route(...)` refine an existing
`apps.task_routing` decision (`chat`, `tool`, `hermes_task`) into one of:

`chat`, `tool`, `hermes_task`, `research`, `coding`, `control`.

- A explicit semantic `intent` (or an already-extended decision route) refines
  `hermes_task` to `research` or `coding` only when the corresponding handler is
  configured (`CapabilityAvailability.research` / `.coding`).
- Missing handlers fall back to the existing route and mark the result
  `degraded=True` / `handler_available=False`.
- `control` routes task-control requests when control is enabled.
- Browser intent never becomes a route; when no driver is configured it falls
  back to the existing path with an explicit "browser automation unavailable"
  reason.
- When `enabled=False`, existing `chat`/`tool`/`hermes_task` decisions are
  returned unchanged; extended intents collapse to the existing path. Wired
  handlers are not called.

### 2. Bounded owner/project context

`build_context_block(...)` / `Phase7Integration.context_block(...)` assemble a
character-bounded block (`max_chars`, default `1200`) containing:

- `[Task]`: `project_id`, `task_id`, durable `task_status` from
  `apps.task_records.snapshot(...)` (owner-scoped by chat/owner id), partial and
  cancel flags, and the latest bounded progress line.
- `[Capabilities]`: compact truthful available/unavailable list derived from
  `apps.capability_context.build_capability_context()`. `browser_automation`,
  `external_account_creation` and `unapproved_deployment` stay explicitly
  unavailable unless a browser driver is actually configured.
- `[Owner Context]`: remaining budget filled from
  `apps.task_routing_context` (owner-scoped, forgetting/secret filtered), when
  `deps` and text are supplied.

Failures reading task records or memory degrade to truthful `unavailable` /
`not_found` / `none` markers and never raise. The rendered string is always
`<= max_chars`.

### 3. Research/coding handler protocols

`ResearchHandler` and `CodingHandler` are structural protocols:

```python
async def handler(request: HandlerRequest) -> HandlerResult: ...
```

`HandlerRequest` carries `text`, `route`, `task_id`, `project_id`, `owner_id`,
`chat_id`, the bounded `context` string and `approval_id`. Handlers may also be
objects exposing `run()`/`execute()` and may return `HandlerResult`, a mapping
with `status`/`summary`/`partial`/`artifacts`, or a string.

`apps.research_pipeline` and `apps.coding_pipeline` are **not** imported at
module load. The lead injects handlers explicitly:

```python
from apps.phase7_integration import (
    Phase7Integration,
    load_coding_handler,
    load_research_handler,
)

integration = Phase7Integration(
    deps=deps,
    research_handler=load_research_handler(),  # or an explicit wrapper
    coding_handler=load_coding_handler(),
)
```

`load_handler(...)` / `load_research_handler()` / `load_coding_handler()` import
on demand and return `None` when the pipeline is absent, preserving the existing
path.

`Phase7Integration.execute(SemanticRequest(...))` invokes a wired handler only
for `research`/`coding` routes. `chat`/`tool`/`hermes_task`/`control` return a
`delegated` `HandlerResult` for the lead's existing runtime.

### 4. Browser and external-effect refusal

- `Phase7Integration.browser_driver_available` is `True` only when an explicit
  driver is injected; otherwise `run_browser_action(...)` raises
  `BrowserDriverUnavailable` for every action (including read-only navigation)
  instead of claiming execution.
- External effects (browser `submit`, deployment, publication, etc.) require an
  owner approval identifier. `run_browser_action(...)` delegates to
  `apps.browser_contract.prepare_action(...)` and raises `ApprovalRequired`
  before touching the driver. `authorize_external_effect(...)` and
  `execute(...)` with `external_effect=True` refuse without `approved` or
  `approval_id`.
- No CAPTCHA, access-control or anti-abuse bypass exists here.

### 5. Disabled compatibility

`Phase7Integration(enabled=False, ...)` never intercepts existing `chat`/`tool`
behavior, never invokes research/coding handlers, and never advertises browser
capability. Existing `HermesIntegration.smart_reply` behavior is unchanged
because no shared module was modified.

## Wiring points for the lead

1. In `apps/hermes_integration.py`: after the existing classifier returns
   `chat`/`tool`/`hermes_task`, optionally call `Phase7Integration.map_route`
   with the semantic intent to refine `hermes_task` to `research`/`coding`/
   `control`; keep `chat`/`tool` returns unchanged.
2. Build the prompt context with `Phase7Integration.context_block(...)` and
   include it alongside the existing `render_capability_context` block without
   replacing owner memory.
3. For `research`/`coding` routes, call `Phase7Integration.execute(...)` with
   wired handlers from `apps/research_pipeline.py` / `apps/coding_pipeline.py`
   (or run through the existing Hermes worker when handlers are absent).
4. Route browser requests through `run_browser_action` only after a contained
   driver exists (see `docs/phase07/BROWSER_GAP.md`); route deployment/publish
   actions through `authorize_external_effect`.

## Verification

```bash
python -m pytest tests/test_phase7_integration.py -q
```

Tests cover route mapping, capability fallback, disabled fallback, no false
browser claim, approval refusal, bounded owner/project context and lazy handler
wiring. No network, production, Railway or shared-file edits are used.
