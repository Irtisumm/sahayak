# Phase 7A status — real capability completion

Date: 2026-12-19
Production deployment: `c4509b92-4c77-4b99-8813-7a4f1570d7c6` (SUCCESS, one replica)
Browser checkpoint: `sahaya-hermes-worker-v8` (Chromium 156 + Node 20 + updated sandbox wrapper/runner; v6 and earlier preserved)
Rolling authorization: **488/1000 requests**, $0.201611; cost cap $1.00 and token limits unchanged. Usage history preserved.

## What is now proven

### Browser

- Production task `browser-live-20261219c` used five `browser_exec` calls, navigated
  to example.com, extracted the title/paragraph, produced a 29,442-byte screenshot
  and a 323-byte result, and delivered both through Telegram; task `succeeded`.
- Real Chromium form acceptance inside `hermes-worker:zk4417-browser`:
  fill preview did not submit; fill executed; submit without approval raised
  `ApprovalRequired`; approved submit posted `name=Alice&email=alice%40example.test`
  to the test server; screenshot 5,392 B, 780x437, SHA-256
  `3abcd26754d5b4df31c03981337857fa6013fdac030ea6e84f32b6365187561b`.
  This is a real contained-browser test, not a production Telegram form workflow.

### Coding

- Production static project `build-a-simple-responsive-portfolio-landing-pa-3`:
  version 1 (3 files, 3,291-byte ZIP) and follow-up version 2 (headline/card
  change, version 1 preserved); both delivered.
- Production React task `task-f0762d30da02af98` built a real Vite/React app:
  10 artifacts including `dist/index.html`, hashed JS/CSS assets, source files
  and `package-lock.json`; task `succeeded`. The built `dist` was served from
  the production volume and returned `<title>Sahayak React Demo</title>`.
- A checkpoint-seeded follow-up (`task-06c99be4863cf41c`) preserved the
  `react-demo/dist/...` structure and succeeded, proving the v8 seed path.
- The production-built `dist` is owner-accessible at
  https://nurturing-embrace-fc4e6dff7fbd787a.up.railway.app/ (Railway Sandbox,
  24-hour idle lifetime); the page returned `<title>Sahayak React Demo</title>`.
  A Chromium screenshot of the same artifact is 14,048 B. The in-worker browser
  screenshot step still failed (port conflict, then timeout).
- The earlier local React fixture also passed install/build/test and produced an
  11,020-byte Chromium screenshot.

### Research

- Production explicit-URL research `research-live-20261219c` fetched four
  official sources, verified four, and delivered a 5,200-byte Bengali report
  with full URLs and access dates.
- Production autonomous research `research-b912427864bd405f` succeeded with
  **6 verified sources**, a 4,830-byte report, and all three outbox messages
  `sent`. No URL list was supplied; discovery ran in production.
- Deterministic discovery without supplied URLs finds the TU Darmstadt,
  Saarland and BTU Cottbus programme pages live.

### Task control and recovery

- Live cancellation with a real sleeping runner: runner PID alive during the
  task, `cancel_agent_task` returned true, the asyncio task finished cancelled in
  **0.38 s**, the durable record became `cancelled`, the active registry was
  empty, and the runner PID no longer existed. `taskkill /T` removed the tree.
- Forced worker-death recovery with a real separate process: the child was
  killed with `taskkill /F /T` (exit 1) while its task was `running`; the runner
  PID was dead; a fresh process found exactly one stale task, retained its
  progress (`fetched official source pages`), chose **resume**, built a resume
  prompt that lists no unverified artifacts, and marked the record `failed`
  with error code `interrupted`. This is a local real-process proof, not a
  production restart.
- Live pause/resume with a real heartbeat runner: `pause_agent_task` suspended
  both the launcher and its python child, the registry became `paused`, the
  heartbeat stayed at 3 for 1.2 s, `/taskresume` returned `resumed`, and the
  heartbeat advanced to 18. The durable `paused` flag was true while paused and
  false after resume. A pause-aware timeout keeps the runner deadline from
  expiring while suspended.
- Checkpoint-based resume with a real process kill: a source task wrote a
  verified artifact + checkpoint and was killed; `resume_agent_task` found the
  stale `running` record, marked it `failed`/`interrupted`, copied only the
  verified artifact and checkpoint into a new seed workspace, built a
  `/workspace/...` continuation prompt, and started a new task. The resumed
  runner read the seeded source artifact and checkpoint, completed, and the new
  record became `succeeded` with `resumed_from` set to the source task.
- Production pause/resume/cancel: task `task-df7764295b1860f7` was started with
  a real Railway Sandbox worker, the control file exposed Sandbox
  `3fe1746e-…`, pause returned true, resume returned `resumed`, cancel returned
  true, and the durable record ended `cancelled`. The remote pause command
  (not just the local launcher) completed successfully.
- Production checkpoint seeding: `task-06c99be4863cf41c` resumed a built React
  `dist` with paths preserved (`/workspace/react-demo/dist/...`) and succeeded.
- Production Telegram approval workflow: `/form <url> name=value ...` creates a
  durable pending approval showing the exact destination and fields, sends
  Approve/Reject inline buttons, and consumes the approval atomically. A real
  approved browser task submitted `https://httpbin.org/forms/post` with
  `custname=Alice`, saved a 63,022-byte response screenshot, and task
  `task-18f3622c3dbded12` succeeded. A replay of the same approval was refused;
  rejection schedules no submission.
- Natural-language owner interface: text is checked before the model for one
  pending approval or one active task. Approve/reject phrases work in English,
  Bengali and Banglish; approval is bound to the exact pending row and owner,
  consumed atomically, and replayed/rejected approvals cannot submit. Ambiguous
  multiple approvals/tasks receive a clarification prompt. Natural status,
  pause, resume and cancel use the existing runtime controls. Slash commands
  and inline buttons remain shortcuts.
- Checkpoint `sahaya-hermes-worker-v8` adds regular-file archive output,
  `node_modules` pruning and the seeded-path fix; v7, v6 and earlier are
  preserved.
- Remote Sandbox control: the deployed runner writes a control file containing
  the created Sandbox id. The host now destroys the remote Sandbox for cancel
  and pauses/unpauses its worker containers through `railway sandbox exec --id`.
  A live Railway Sandbox test verified remote container state changed
  `Paused=false → true → false` under pause/unpause; the temporary Sandbox was
  then destroyed. This is separate from local launcher suspension.

### Focused regression

- `test_task_control`, `test_task_recovery`, `test_task_lifecycle`,
  `test_task_records`, `test_agent_tasks`, `test_worker`,
  `test_acceptance_runner`, `test_phase06_sandbox_task_runner` and the
  Railway sandbox tests: **179 passed**.
- `test_coding_react`, `test_source_discovery`, `test_research_task`:
  **27 passed** (run before the pause/resume changes).
- Full suite before deployment: **1729 passed, 6 skipped**, no failures.

## Focused independent review

A read-only review of the approval, discovery, React, recovery and cancellation
paths found three concrete issues, now fixed and retested:

- a bare TLD passed as an expected domain could suffix-match every host under
  it; domain matching now rejects dotless domains;
- an `ApprovalRecord` with `url=None` could match a request with no destination;
  external actions now require an explicit pinned URL;
- a progress list containing only empty strings produced a false `resume`
  decision; recovery now requires non-blank progress.

The review also suggested removing the `returncode is not None` guard before
tree kill. That guard is retained deliberately: killing a recycled PID after
the launcher has already exited is worse than the rare orphan risk, and the
live cancellation test confirms the tree is removed while the launcher is
alive.

## Remaining Phase 7A gaps

1. **In-worker React browser preview:** the production React build and served
   `dist` are proven and a Chromium screenshot of the production artifact was
   captured locally, but the worker-internal browser screenshot step failed
   (port conflict, then timeout).
2. **Telegram callback transport:** the approval message and inline buttons are
   durably queued, and the approve/reject handler path plus one-time consumption
   are verified; the owner has not independently clicked the live inline button
   in this round.
3. **Telegram command path:** the live research, React, approval and
   pause/resume tasks were driven through the deployed runtime as the owner
   chat; real inbound Telegram `/command` updates were not re-exercised.
4. **Independent final review:** the fresh review agent failed on a provider
   rate limit. The lead's focused review and 1,729-test regression passed, but
   a separate final QA sign-off is still missing.

## Capacity

The owner raised the rolling request ceiling from 300 to **1000** without
resetting the ledger. Current usage is **488/1000**, history and `auth_id`
preserved, with `max_input_tokens=10000000`, `max_output_tokens=500000` and
`max_cost_usd=1.0` unchanged. No further capacity wait is required.

The prepared app-direct acceptance (one research synthesis + a small React
build) fits at 08:49:30Z with 12 free. A browser-assisted research retry needs a
larger margin; 09:07:55Z (20 free) or 10:43:30Z (60 free) is safer.

## Delivered and live

| Workstream | Delivered | Evidence |
| --- | --- | --- |
| 1. Task Runtime and Recovery | Durable records; progress, artifacts, partial/failure/cancel states; `/tasks`, `/taskstatus`, `/taskpause`, `/taskresume`, `/taskcancel`; real process-tree suspend/resume; checkpoint seed/continuation; restart recovery | `apps/task_records.py`, `apps/task_recovery.py`, `apps/task_control.py`, `apps/agent_tasks.py`; real-process tests above |
| 2. Coding and Persistent Projects | `/build new` and `/build <project_id> ...`; per-file generation fallback; static validation; immutable versions; ZIP delivery; bounded React plan | `apps/coding_task.py`, `apps/coding_pipeline.py`, `apps/project_workspace.py`, `apps/coding_react.py`; live static project + local React fixture |
| 3. Browser Automation | Chromium/Node worker image; Hermes `browser` toolset; approval-gated session; screenshot metadata | `deploy/phase05-acceptance/Dockerfile.browser`, `apps/browser_session.py`; live task + container form test |
| 4. Research and Evidence | `/research <topic> [| URLs]`; deterministic discovery; real fetch, grading, JSONL evidence, one synthesis call, Markdown delivery | `apps/research_task.py`, `apps/source_discovery.py`, `apps/research_evidence.py`; live explicit-URL report + live discovery |
| 5. Hermes and Context Integration | Capability context; extended route adapter; browser/approval boundaries | `apps/capability_context.py`, `apps/hermes_integration.py`, `apps/phase7_integration.py` |
| 6. Independent QA | Contract tests for state, recovery, projects, evidence, browser honesty, secret paths | `tests/test_phase7a_e2e_contracts.py`, `docs/phase07/REAL_ACCEPTANCE.md` |

## Production state

- Deployment `41d1ec11-b735-47d6-baf3-d0a1432aca66` is live with the correct
  `Dockerfile.railway` entrypoint and Telegram polling; the earlier upload that
  used the legacy root Dockerfile was replaced.
- Persistence audit after the correct rollout: `integrity_ok=true`,
  `startup_safe=true`, 0 foreign-key violations, volume mounted.
- DB integrity OK, one replica, checkpoint `sahaya-hermes-worker-v8`.
- 488/1000 requests used; the owner-authorized ceiling increase did not reset usage history.
- No further live model calls were made while preparing this status.
