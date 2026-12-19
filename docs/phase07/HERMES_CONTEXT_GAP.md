# Phase 7A Hermes and Context Integration Gap

Date: 2026-12-19
Workstream: 5 — Hermes and Context Integration
Scope of this workstream: `apps/capability_context.py`,
`tests/test_capability_context.py`, this gap note. No shared file was edited.

## 1. What already exists (verified in source)

- **Three-route semantic classifier.** `apps/hermes_integration.py` classifies a
  message into `chat`, `tool` (lightweight registry tools) or `hermes_task`
  (Hermes worker). Tool schemas and the classifier prompt come from
  `apps/task_routing.py` (`routing_tools`, `routing_system_prompt`,
  `parse_route_decision`, `validate_decision`) with an internal fallback.
- **Owner-scoped routing context.** `apps/hermes_integration.py::_routing_context_text`
  calls `apps/task_routing_context.py::build_routing_context`, which returns a
  bounded `RoutingContext` (`profile`, `relevant_memory`, `recent_conversation`,
  `rendered`) filtered by owner and forgetting/supersession/secret rules.
- **Truthful prompt claims (static).** `prompts/chat_system.yaml` advertises
  Hermes research, code/website and PDF/Excel/document/report generation and
  delivery, and requires real retrieval for research.
- **Hermes worker toolsets.** `deploy/phase05-acceptance/run_acceptance.py`
  launches Hermes with `DEFAULT_TOOLSETS = "file,terminal,skills"` (and
  `+cronjob` for scheduled acceptance). `apps/agent_tasks.py::_run_subprocess`
  passes the user request through that runner and verifies artifacts.
- **Lightweight tools.** `core/tools/policy.py::_ENABLED_TOOLS` allows
  `get_current_time`, `get_weather`, `web_search`, `calculator`,
  `generate_markdown`, `generate_csv`, sandbox list/read/write; `run_code` is
  policy-disabled. `core/tools/registry.py::ToolRegistry.protocol_prompt`
  renders only enabled tools.
- **Scheduling.** `apps/scheduler_lite.py` and `core/scheduler/engine.py`
  provide durable owner schedules; gated by `SAHAYAK_SCHEDULER_ENABLED` and
  `OWNER_TELEGRAM_ID`.
- **New capability data.** `apps/capability_context.py` holds the truthful
  `Capability(name, available, evidence, limitation)` list and a Bengali/English
  renderer. It is not yet imported by any shared module.

## 2. Actual missing wiring

### 2.1 Chat prompt has no rendered capability context

`apps/hermes_integration.py::HermesIntegration._build_messages` appends only
static `TASK ROUTING` and `SOURCE ATTRIBUTION` blocks plus memory context. It
never renders current capability availability.

Consequences:

- The static instruction advertises Hermes file/artifact creation regardless of
  whether the acceptance runner is configured or enabled
  (`apps/agent_tasks.py::config_from_settings`); the same is true of the static
  wording in `prompts/chat_system.yaml`.
- Scheduling, memory, calculator and web-search boundaries are not described to
  the chat model, so it can over-claim or under-claim without a shared source
  of truth.
- Browser automation is absent from the prompt rather than stated as
  unavailable; a model can invent a browser action.

### 2.2 Classifier does not see capabilities or discovered tools

`apps/hermes_integration.py::_classify_route` sends
`_routing_system_prompt(context)` as the system message. `context` is only
`RoutingContext.rendered` (owner memory) from `_routing_context_text`.
`apps/task_routing.py::_bounded_context` truncates that context to
`MAX_CONTEXT_CHARS = 1200`, so simply concatenating a large capability block
into `context` would evict memory.

Missing pieces:

- **No capability context in the classifier.** The router does not know that
  browser automation, external account creation and unapproved deployment are
  unavailable, or that scheduling exists. It also cannot say whether Hermes
  worker execution is actually enabled at runtime.
- **No runtime tool discovery.** `_routing_tools()` returns the static three
  route tools from `apps.task_routing.routing_tools()`. It does not read
  `core.tools.policy.enabled_tools()` or `ToolRegistry.enabled_tools()`;
  `apps/worker/handlers.py` only appends `registry.protocol_prompt()` when the
  lightweight `chat_with_tools` path runs, after routing has already happened.
- **No Hermes toolset/skills/MCP discovery.** The worker toolset string is
  fixed in `deploy/phase05-acceptance/run_acceptance.py::DEFAULT_TOOLSETS`;
  `SAHAYAK_TASK_SKILLS_DIR` is passed to the runner but is not surfaced to
  chat or routing. No MCP server or delegation capability is discovered or
  advertised. Browser/computer-use tools remain forbidden by policy
  (`docs/phase07/BROWSER_GAP.md`).
- **No route for scheduling.** `apps/task_routing.py` defines only `chat`,
  `tool`, `hermes_task`; scheduling requests have no explicit capability path
  and rely on generic routing.

### 2.3 Routing context has no capability or project section

`apps/task_routing_context.py::RoutingContext` carries only `text`, `profile`,
`relevant_memory`, `recent_conversation`, `rendered`. `_render_bounded` renders
three sections; `_BLOCK_HEADERS` maps only existing memory headers. There is no
`capabilities` field, no project context field, and `build_routing_context`
does not accept a conversation id from `_routing_context_text` (it resolves the
owner's latest conversation). `_classify_route` also runs before `_memory_context`,
so capability context is not available anywhere in the routing turn today.

## 3. Next minimal integration point (lead-owned, do not edit here)

Per `docs/phase07/INTERFACES.md` §5, the lead owns `apps/hermes_integration.py`,
`apps/task_routing_context.py` and `apps/worker/handlers.py`.

**Minimal first step — `apps/hermes_integration.py` only:**

1. Import `render_capability_context` from `apps.capability_context`.
2. In `HermesIntegration._build_messages`, append
   `render_capability_context("bn")` (bounded, ~2 KB) to the system message
   after the existing `SOURCE ATTRIBUTION` block and before memory context.
   This gives the chat model one truthful source for available/unavailable
   capabilities without touching `prompts/chat_system.yaml`.
3. In `HermesIntegration._classify_route`, append
   `render_capability_context("bn")` to the system content **after**
   `_routing_system_prompt(context)` is returned, so the capability block is
   not truncated by `apps/task_routing.py::MAX_CONTEXT_CHARS`. Keep the
   classifier's `context_present` log field unchanged or add a separate
   boolean; do not log user text.

No new model/provider settings are required; when the capability renderer is
absent or raises, fall back to the existing prompt text (fail-open, matching
the current `hermes` behavior).

**Optional second step — `apps/task_routing_context.py`:**

If capability context must travel with owner context (for example, to share it
with future callers), add `capabilities: str = ""` to `RoutingContext` and a
bounded fourth section in `_render_bounded`, sourced from
`build_capability_context()`/`render_capability_context()`. Keep memory
sections prioritized; the classifier's 1200-character cap still applies, so
the capability rendering must be compact if placed inside `rendered`.

**Tool-discovery follow-up (after the minimal step):**

- Extend `build_capability_context()` with optional runtime inputs (for example
  enabled registry tool names from `core.tools.policy.enabled_tools()` and
  Hermes acceptance-runner availability from
  `core.config.Settings`/`apps.agent_tasks.config_from_settings`) and render
  only what is actually enabled for this process.
- Keep `apps/worker/handlers.py` as the execution point; the router only needs
  truthful names/descriptions, not callable endpoints or credentials.
- Do not enable `run_code`, browser/computer-use tools or MCP browser servers as
  part of this wiring; those require the separate approvals described in
  `docs/phase07/BROWSER_GAP.md`.

## 4. Evidence and tests

- `apps/capability_context.py` — pure, offline, deterministic; no per-request
  or per-person text. Available items: chat, calculator, memory, web_search,
  Hermes file/terminal/research/PDF/XLSX/document delivery, scheduling.
  Unavailable items: browser automation, external account creation, unapproved
  deployment.
- `tests/test_capability_context.py` asserts truthful availability flags,
  evidence paths exist, the browser capability is unavailable and never claimed
  available, and no generic refusal to create files appears in either language.
- Run: `python -m pytest tests/test_capability_context.py -q`
