# Phase 7A task lifecycle (Workstream 4)

Date: 2026-12-19
Exclusive deliverables: `apps/task_lifecycle.py`,
`tests/test_task_lifecycle.py`, this document. No shared file was edited.

## Purpose

The foundation has durable records (`apps/task_records.py`), stale-task
recovery (`apps/task_recovery.py`), an active registry and `/tasks`,
`/taskstatus`, `/taskcancel` (`apps/task_control.py`, `apps/agent_tasks.py`).
Live pause/resume of a running worker was not proven. `apps/task_lifecycle.py`
adds the explicit state machine that a worker and the control handlers can
share. It imports `task_control`, `task_records` and `task_recovery`; it does
not edit them and never kills a process.

## States

| State | Meaning | `tasks.status` |
| --- | --- | --- |
| `queued` | accepted, not started | `queued` |
| `running` | worker executing | `running` |
| `pausing` | pause requested; waiting for a safe boundary | `running` |
| `paused` | worker acknowledged pause at a boundary | `running` |
| `resuming` | owner/capacity resume accepted; waiting for worker ack | `running` |
| `waiting_capacity` | checkpointed because budget/capacity is unavailable | `running` |
| `cancelling` | cancel requested; stops at the next safe boundary | `running` |
| `cancelled` | terminal, cancel precedence | `cancelled` |
| `completed` | terminal success | `succeeded` |
| `failed` | terminal failure | `failed` |

`waiting_capacity` and the other intermediate states map to durable `running`
because the existing `tasks.status` check constraint has no such values.
`record_metadata(snapshot)` returns the lifecycle state and checkpoint for the
lead to store in the existing JSON plan/result columns.

## Transitions

- `queued -> running` via `start()`.
- `running|resuming -> pausing` via `request_pause()`; `pausing -> paused` via
  `acknowledge_pause()` at a safe boundary. `request_resume()` on `pausing`
  cancels a not-yet-observed pause and returns to `running`.
- `paused -> resuming` via `request_resume()`; `resuming -> running` via
  `acknowledge_resume()`.
- `running|resuming -> waiting_capacity` at a boundary when the capacity
  callback reports no capacity, or explicitly via `pause_for_capacity()`.
- `waiting_capacity -> resuming` via `request_resume()` or `resume_ready()`
  only once capacity is available again.
- Any non-terminal state `-> cancelling` via `request_cancel()`; cancel is
  sticky and overrides pause/resume/capacity. `cancelling -> cancelled` via
  `acknowledge_cancel()` or `finalize(...)`. `finalize()` always resolves a
  pending cancel to `cancelled`, even if the worker reported completion.
- Terminal states have no outgoing transitions. Illegal moves raise
  `IllegalTransitionError`. Unknown or wrong-owner tasks raise
  `task_control.TaskNotFoundError` (decision/boundary/transition/start) or
  return `False`/`None` (control/record/finalize helpers) without disclosing
  existence.

## Safe-boundary decisions

`check_boundary(slug, owner_id, checkpoint=..., progress=..., artifacts=...)`
returns a `BoundaryResult` with `.decision`:

1. `cancel` when a cancel is pending (`BoundaryDecision.CANCEL`).
2. `pause` when a pause is pending/acknowledged (`BoundaryDecision.PAUSE`).
3. `wait_capacity` when the task is already waiting or the capacity callback
   reports no capacity (`BoundaryDecision.WAIT_CAPACITY`).
4. `continue` otherwise (`BoundaryDecision.CONTINUE`).

`BoundaryDecision.control_decision` maps continue/pause/cancel to the existing
`task_control.ControlDecision`; `wait_capacity` has no control-plane equivalent
and returns `None`. Optional checkpoint/progress/artifact arguments are
recorded at the boundary so pause, cancel and budget waits preserve work.

## Budget-capacity callback

```python
from apps.task_lifecycle import CapacityStatus, TaskLifecycleManager

def capacity_check() -> bool | CapacityStatus:
    return CapacityStatus(available=budget.has_room(), reason="rolling_budget")

lifecycle = TaskLifecycleManager(capacity_check=capacity_check)
```

At a safe boundary, when the probe returns `False` (or raises, or returns a
`CapacityStatus(available=False, ...)`), the task is marked
`waiting_capacity`, not failed, and its checkpoint/progress/artifacts stay
intact. The probe exception is recorded as `capacity_probe_error:<Type>` and
treated as unavailable; no task failure is raised. When capacity returns,
`request_resume()` or `resume_ready(owner_id)` moves the task to `resuming`
and the worker acknowledges with `acknowledge_resume()`.

## Resume prompt and state preservation

`LifecycleSnapshot` preserves `goal`, `progress`, `checkpoint`, `artifacts`,
counters and timestamps across pause, cancel and capacity waits.
`snapshot.resume_prompt` calls `apps.task_recovery.build_resume_prompt` using
`apps.task_records.TaskSnapshot` and appends the saved checkpoint. The prompt
reuses verified artifacts only (unverified artifacts are excluded by the shared
builder), lists recorded progress, and tells the worker not to repeat completed
work. `manager.restore(task_records_snapshot, owner_id=...)` adopts a
non-terminal durable snapshot back into `queued`/`paused` (or `cancelling`
when `cancel_requested` is set).

## Integration points (imports only)

- `TaskLifecycleManager` is thread/async-safe (`RLock`), performs no I/O, no
  process control and no DB writes.
- `task_control`: reuses `ControlDecision`, `TaskControlError` (as the base of
  `TaskLifecycleError`), `TaskNotFoundError` and `DuplicateTaskError`.
- `task_records`: builds `TaskSnapshot` for resume prompts, uses `TASK_SCHEMA`
  in `record_metadata()`, and exposes caller-invoked async adapters
  `sync_checkpoint(deps, snapshot)` and `sync_terminal(deps, snapshot, ...)`
  that mirror a checkpoint or terminal state through `task_records`.
- `task_recovery`: `snapshot.resume_prompt` delegates to
  `build_resume_prompt()`.

The lead can wire this into `apps/agent_tasks.py` / `apps/worker/handlers.py`
by creating one manager per runtime, using `register_running()` on task start,
calling `check_boundary()` between steps, persisting checkpoint/artifacts via
`task_records`, and routing `/taskpause`, `/taskresume`, `/taskcancel` to the
owner-scoped control methods. Shared files were not modified here.

## Verification

```bash
python -m pytest tests/test_task_lifecycle.py -q
```

Tests cover pause at a safe boundary, resume with prompt/state preservation,
cancel precedence over pause/resume/capacity, capacity checkpoint and resume
(including probe failure and `resume_ready`), illegal transitions, owner
isolation, and restore/metadata integration. They use no DB writes, process
kills, network or production access.
