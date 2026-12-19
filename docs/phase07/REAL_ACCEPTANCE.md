# Phase 7A Real Acceptance

Date: 2026-12-19
Workstream: 6 — Independent QA
Scope: Stage A practical completion evidence from `docs/phase07/SAHAYAK_MASTER_PLAN.md` v1.1.

## Live acceptance update (2026-12-19)

- **Browser:** production task `browser-live-20261219c` used five `browser_exec`
  calls, extracted example.com, produced a 29,442-byte screenshot and a 323-byte
  result, and delivered both through Telegram. The worker checkpoint is
  `sahaya-hermes-worker-v8` (Chromium 156 + Node 20).
- **Browser form:** a real Chromium test inside the worker image proved
  approval-gated submission: no submit on preview, `ApprovalRequired` without an
  approval record, approved POST received by the test server, screenshot
  5,392 B with SHA-256
  `3abcd26754d5b4df31c03981337857fa6013fdac030ea6e84f32b6365187561b`.
  This was a local test surface, not a production Telegram task.
- **Coding:** production project `build-a-simple-responsive-portfolio-landing-pa-3`
  created version 1 (3 files, 3,291-byte ZIP) and version 2 (headline/card
  change, version 1 preserved), both delivered. A real local React/Vite fixture
  passed install/build/test and produced a Chromium screenshot of `dist` via a
  Vite preview; the bot-driven React build is still pending.
- **Research:** production task `research-live-20261219c` fetched four official
  university URLs and delivered a 5,200-byte Bengali report. Deterministic
  discovery without supplied URLs now finds TU Darmstadt, Saarland and BTU
  Cottbus programme pages; topic-only synthesis has not run since capacity
  reached 8 requests.
- **Task controls:** live cancellation of a real sleeping runner completed in
  0.3–0.38 s, persisted `cancelled`, and left no runner process. Forced worker
  death (`taskkill /F /T`) was recovered from the DB alone: progress retained,
  decision `resume`, record marked `failed`/`interrupted`, no unverified
  artifacts claimed. `/taskpause` suspended the real runner tree and froze its
  heartbeat; `/taskresume` continued it. A killed task was then resumed from its
  verified artifact and checkpoint into a fresh workspace, and the resumed
  runner completed with `resumed_from` provenance. These are local real-process
  proofs; the production Telegram command path is still pending.
- **Production:** deployment `41d1ec11-b735-47d6-baf3-d0a1432aca66`, one
  replica, DB integrity OK. Rolling authorization 292/300, $0.12367108; limits
  unchanged.

The sections below remain the independent QA baseline and identify what was not
yet proven at that time; see `docs/phase07/PHASE7A_STATUS.md` for the current
status and `docs/phase07/CAPACITY_RESUME.md` for exact release times.

Independent QA ran offline only: no production, Railway, browser, network, web
search, credential or live Hermes worker was used. `tests/test_phase7a_e2e_contracts.py`
contains contract tests for task state, recovery, project versions, research
evidence, browser approval/no-driver honesty and sensitive path/caption
filtering. Those tests verify contracts and honest boundaries; **they do not
fake or substitute for any live workflow**.

## Five Stage A criteria

### 1. Responsive normal chat and control messages while a long task is running, with honest progress

- **Evidenced today (offline/contract level):** Durable task records with
  progress, checkpoints, artifacts and partial/failure/cancel states
  (`apps/task_records.py`, `tests/test_task_records.py`,
  `tests/test_phase7a_e2e_contracts.py`). Bounded progress notices are queued
  through the durable outbox (`apps/agent_tasks.py::_send_progress_updates`,
  covered by `tests/test_agent_tasks.py::test_long_task_sends_durable_progress_notices`).
  An in-process control registry and tests exist (`apps/task_control.py`,
  `tests/test_task_control.py`), but the control path is not yet wired into the
  shared handler/runtime flow. `docs/phase07/PHASE7A_STATUS.md` reports the
  deployed foundation (`77dba969-07e8-422a-a07d-9476702398ab`, one replica,
  `recovered_tasks=0`); independent QA did not re-verify production.
- **Missing live evidence:** One real long-running Sahayak/Hermes task while the
  owner sends normal chat plus status/pause/resume/cancel messages and receives
  timely, honest progress and control responses. The live `/taskstatus` and
  `/taskcancel` control path, and cancellation of a running Hermes subprocess,
  are not yet evidenced.

### 2. One real functional coding project, runnable/tested, previewed where supported, then updated in place by a follow-up instruction

- **Evidenced today (offline/contract level):** Owner-scoped persistent project
  store with immutable versions, atomic commit, staging, path/credential guards
  and a follow-up prompt builder (`apps/project_workspace.py`,
  `tests/test_project_workspace.py`, `tests/test_phase7a_e2e_contracts.py`).
  Contract tests confirm version 1 remains byte-for-byte immutable while a
  follow-up creates version 2 and moves the `current` pointer. Per
  `docs/phase07/PHASE7A_STATUS.md`, the store is **not yet wired into a live
  Hermes task**.
- **Missing live evidence (coding follow-up):** A real Hermes coding task that
  builds a functional responsive project, runs/tests it, validates artifacts and
  produces a viewable preview where supported, delivers source/download, and
  then handles a real owner follow-up instruction in the same project: edits
  files in place, preserves version 1, commits version 2, re-runs the relevant
  build/tests and reports changed files and verification results. No such live
  run exists today.

### 3. One real browser data-extraction workflow and safe approval-controlled form workflow

- **Evidenced today (offline/contract level):** URL validation, approval gating
  for external actions, dry-run form preview with sensitive-field redaction, and
  an explicit no-driver report (`apps/browser_contract.py`,
  `tests/test_browser_contract.py`, `tests/test_phase7a_e2e_contracts.py`).
  `BROWSER_DRIVER_AVAILABLE` is `False`; every preview reports
  `dry_run: true`, `executed: false`, `driver_available: false`, `driver: null`.
  `apps/capability_context.py` truthfully marks browser automation unavailable.
  `docs/phase07/BROWSER_GAP.md` records that the worker image has no browser
  binary/driver and only HTTP-egress retrieval.
- **Missing live evidence (browser extraction/form):** A contained browser
  runtime or approved MCP browser wired into the worker and enabled behind an
  explicit config flag; a real permitted public-site navigation, page inspection
  and structured data extraction by Sahayak; a real form prepared/filled as a
  dry run without submission; and approval-controlled submission validated on
  an appropriate test surface with an approval record, honest preview of
  external effects, and no CAPTCHA/access-control bypass.

### 4. One real multi-source research report generated and delivered by Sahayak, with relevant official URLs or other appropriate primary sources

- **Evidenced today (offline/contract level):** Source URL validation rejecting
  non-http(s), credentials, loopback/private/link-local hosts; honest grading
  (`verified` / `blocked` / `empty` / `irrelevant`); full absolute URL plus
  access-date rendering; JSONL persistence; rejection of wrong/empty/blocked
  pages (`apps/research_evidence.py`, `tests/test_research_evidence.py`,
  `tests/test_phase7a_e2e_contracts.py`). Durable task records and honest partial
  delivery exist and are contract-tested (`apps/agent_tasks.py`,
  `tests/test_phase07_qa_contracts.py`). The recorded live research-routing run
  stopped at the source-attribution criterion and honestly reported no relevant
  source; the prior 10-university PDF was compiled manually by ZCode from
  official sources and sent through the bot, not produced autonomously by
  Hermes (`docs/phase07/QA_PLAN.md`, `docs/phase07/PHASE7A_STATUS.md`).
- **Missing live evidence (autonomous research):** One real owner-relevant
  multi-source research task completed autonomously by Sahayak/Hermes with real
  web search/retrieval, primary or authoritative sources, persisted evidence
  JSONL with full absolute URLs and access dates, rejected failed/empty/blocked
  pages, and a source-backed final report generated and delivered through
  Telegram by Sahayak itself. No new autonomous multi-source Hermes report has
  been generated and delivered end-to-end.

### 5. Preserve/recover work after an interruption; cancellation stops further work and unintended pending external actions; existing production features, owner data and accounting remain intact

- **Evidenced today (offline/contract level):** Durable `tasks`-table records
  with status/progress/checkpoint/artifacts/partial/cancel flags
  (`apps/task_records.py`). Owner-scoped detection of stale `running` tasks,
  resume/retry/fail decisions, resume prompts that include only verified
  artifacts, and honest interrupted marking as `failed` (never `succeeded`)
  (`apps/task_recovery.py`, `tests/test_task_recovery.py`,
  `tests/test_phase7a_e2e_contracts.py`). `docs/phase07/PHASE7A_STATUS.md`
  reports the production persistence audit (`integrity_ok=true`,
  `startup_safe=true`, foreign-key violations `0`, `recovered_tasks=0`, one
  replica) and notes that live `/taskcancel` wiring and subprocess interruption
  remain unfinished; independent QA did not re-verify production or accounting.
- **Missing live evidence:** A real useful long task interrupted by worker
  exit/restart (or budget exhaustion) with saved progress/checkpoint, an
  evidenced recovery decision, and a correct resume that reuses verified work
  without duplicating verified artifacts or external effects. A live
  cancellation of a running Hermes task must stop further work within the
  supported execution boundary and prevent unintended pending external actions.
  Independent live confirmation is also missing that existing production
  features, owner data and aggregate accounting remain intact.

## Exact missing live evidence summary

1. **Coding follow-up:** no live Hermes project build + run/test + preview
   followed by an in-place owner follow-up creating version 2 with preserved
   version 1 and re-run verification.
2. **Browser extraction/form:** no contained browser driver or approved MCP
   browser; no real public-site extraction, real dry-run form preparation, or
   approval-controlled form submission on a test surface.
3. **Autonomous research:** no real multi-source Hermes research report
   generated and delivered through Telegram by Sahayak with verified full
   official/primary-source URLs and persisted evidence; prior PDF was manually
   compiled by ZCode.
4. **Control and recovery:** no live demonstration of responsive chat/control
   during a long task, live `/taskstatus`/`/taskcancel` with subprocess
   interruption, or real interruption/restart recovery and cancellation.
5. **Production continuity:** production persistence/accounting/owner-data
   continuity is reported in `docs/phase07/PHASE7A_STATUS.md`, not independently
   re-verified by this offline QA pass.
