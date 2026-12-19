# Harness engineering patterns adopted (Phase 7A Workstream 1)

Reviewed: 2026-12-19
Source: <https://github.com/walkinglabs/awesome-harness-engineering> (README only)
License: the curated collection is CC0-1.0. It is a list of patterns/resources,
not a standalone runtime. No repository code was cloned, installed, vendored or
called at runtime; linked implementations carry their own licenses and were not
adopted. `apps/task_control.py` uses the Python standard library only and makes
no network or external calls.

## Adopted in `apps/task_control.py`

| Pattern from the collection | How it is applied here |
| --- | --- |
| Clean pause/resume with explicit state ownership | `ActiveTaskRegistry` owns live task state; `request_pause` sets a flag, the worker observes a `PAUSE` decision at a safe boundary and calls `acknowledge_pause`, and `request_resume` clears it. A paused task never unregisters as a fake success. |
| Preemptive user/owner input and lifecycle controls | `request_pause`, `request_resume` and `request_cancel` are owner-scoped, thread/async-safe flags. Cancel is sticky and overrides pause; nothing kills a process, the worker stops at its next boundary. |
| Terminal states and lifecycle hooks | Live states are `running`, `pausing`, `paused`, `cancelling`. `unregister(final_status=...)` accepts only explicit terminal outcomes (`completed`, `failed`, `cancelled`, `paused`) and returns the final snapshot. |
| Bounded subagent/task parallelism | Configurable `max_concurrent` (default 2) caps registered active tasks; overflow raises `ConcurrencyLimitError`; unregistering releases a slot. |
| Recovery checkpoints and verified artifacts | The registry stores the latest checkpoint path and merged artifact metadata (including `verified`), preserves them across pause/cancel and returns them on unregister so the caller can persist them through `apps/task_records.py`. |
| Explicit work claims / ownership | Slugs are unique while active (`DuplicateTaskError`); every read/control path requires the owning `owner_id` and does not reveal another owner's task. |

## Not adopted now (and why)

- **Spend ledger / budget circuit breakers**: existing rolling-budget accounting
  remains authoritative; duplicating it here would create a second truth store.
- **Isolated git worktrees per task**: belongs to coding/project workspace
  execution, not the in-process control registry.
- **Shared SQLite task queue / durable event log**: the existing `tasks` table
  and `apps/task_records.py` already provide durable state; this module adds no
  migration and no second database.
- **Linked third-party harness implementations**: not installed; licenses and
  compatibility would need separate review before adoption.

## Boundary

`apps/task_control.py` is not wired into shared files by this workstream. The
lead owns integration into `apps/agent_tasks.py`, `apps/hermes_integration.py`
and worker handlers, and should mirror final outcomes/artifacts into
`apps/task_records.py`.
