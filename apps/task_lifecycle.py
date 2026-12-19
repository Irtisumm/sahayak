"""Owner-scoped Phase 7A task lifecycle state machine.

This module builds on :mod:`apps.task_control` (live owner-scoped control and
bound decisions), :mod:`apps.task_records` (durable record shape) and
:mod:`apps.task_recovery` (resume prompt builder) without modifying any of
them. It adds the explicit lifecycle the current foundation lacks:

``queued -> running -> pausing -> paused -> resuming -> running``,
``running/resuming -> waiting_capacity -> resuming`` and the terminal
``completed`` / ``failed`` / ``cancelled`` states.

Design rules:
- Owner checks are fail-closed and never disclose another owner's task.
- Cancel is sticky and always overrides pause, resume and capacity waits.
- Budget exhaustion never turns a task into a failure: the worker records a
  checkpoint at a safe boundary and the task waits in ``waiting_capacity``
  until the capacity callback reports availability again.
- Pause/resume preserves goal, progress, checkpoint, verified artifacts and a
  recovery-compatible resume prompt.
- Nothing here kills a process, writes the database or performs I/O. The
  optional :func:`sync_terminal` and :func:`sync_checkpoint` helpers are
  explicit caller-invoked adapters for :mod:`apps.task_records`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from apps import task_control, task_records, task_recovery

if TYPE_CHECKING:
    from core.deps import Deps

_MAX_PROGRESS = 40
_MAX_TEXT = 2000
_MAX_GOAL = 8000


class LifecycleState(StrEnum):
    """Explicit states tracked for an owner task."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    RESUMING = "resuming"
    WAITING_CAPACITY = "waiting_capacity"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"


TERMINAL_STATES = frozenset(
    {LifecycleState.CANCELLED, LifecycleState.COMPLETED, LifecycleState.FAILED}
)

_ALLOWED_TRANSITIONS: dict[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.QUEUED: frozenset(
        {
            LifecycleState.RUNNING,
            LifecycleState.CANCELLING,
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
        }
    ),
    LifecycleState.RUNNING: frozenset(
        {
            LifecycleState.PAUSING,
            LifecycleState.WAITING_CAPACITY,
            LifecycleState.CANCELLING,
            LifecycleState.COMPLETED,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    ),
    LifecycleState.PAUSING: frozenset(
        {
            LifecycleState.PAUSED,
            LifecycleState.RUNNING,
            LifecycleState.CANCELLING,
            LifecycleState.COMPLETED,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    ),
    LifecycleState.PAUSED: frozenset(
        {
            LifecycleState.RESUMING,
            LifecycleState.CANCELLING,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    ),
    LifecycleState.RESUMING: frozenset(
        {
            LifecycleState.RUNNING,
            LifecycleState.PAUSING,
            LifecycleState.WAITING_CAPACITY,
            LifecycleState.CANCELLING,
            LifecycleState.COMPLETED,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    ),
    LifecycleState.WAITING_CAPACITY: frozenset(
        {
            LifecycleState.RESUMING,
            LifecycleState.CANCELLING,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    ),
    LifecycleState.CANCELLING: frozenset({LifecycleState.CANCELLED}),
    LifecycleState.CANCELLED: frozenset(),
    LifecycleState.COMPLETED: frozenset(),
    LifecycleState.FAILED: frozenset(),
}

_DURABLE_STATUS: dict[LifecycleState, str] = {
    LifecycleState.QUEUED: "queued",
    LifecycleState.RUNNING: "running",
    LifecycleState.PAUSING: "running",
    LifecycleState.PAUSED: "running",
    LifecycleState.RESUMING: "running",
    LifecycleState.WAITING_CAPACITY: "running",
    LifecycleState.CANCELLING: "running",
    LifecycleState.COMPLETED: "succeeded",
    LifecycleState.FAILED: "failed",
    LifecycleState.CANCELLED: "cancelled",
}


class TaskLifecycleError(task_control.TaskControlError):
    """Base error for lifecycle contract violations."""


class IllegalTransitionError(TaskLifecycleError):
    """Raised when a state transition is not permitted."""


class BoundaryDecision(StrEnum):
    """Decision returned to a worker at a safe boundary."""

    CONTINUE = "continue"
    PAUSE = "pause"
    WAIT_CAPACITY = "wait_capacity"
    CANCEL = "cancel"

    @property
    def control_decision(self) -> task_control.ControlDecision | None:
        """Map to the existing control-plane enum where one exists."""
        if self is BoundaryDecision.CONTINUE:
            return task_control.ControlDecision.CONTINUE
        if self is BoundaryDecision.PAUSE:
            return task_control.ControlDecision.PAUSE
        if self is BoundaryDecision.CANCEL:
            return task_control.ControlDecision.CANCEL
        return None


@dataclass(frozen=True, slots=True)
class CapacityStatus:
    """Result of a budget/capacity probe.

    A callback may return a plain ``bool`` or this richer value when it wants
    to report a reason without marking the task failed.
    """

    available: bool
    reason: str | None = None


CapacityCallback = Callable[[], bool | CapacityStatus]


@dataclass(frozen=True, slots=True)
class LifecycleSnapshot:
    """Immutable, owner-free view of one lifecycle task."""

    slug: str
    owner_id: str
    task_id: str | None
    state: LifecycleState
    goal: str
    progress: tuple[str, ...]
    checkpoint: str | None
    artifacts: tuple[dict[str, Any], ...]
    pause_requested: bool
    cancel_requested: bool
    resume_count: int
    capacity_wait_count: int
    capacity_reason: str | None
    error: str | None
    created_at: str
    updated_at: str
    finished_at: str | None

    @property
    def durable_status(self) -> str:
        """Status mapped onto the existing ``tasks.status`` check constraint."""
        return durable_status(self.state)

    @property
    def resume_prompt(self) -> str:
        """Recovery-compatible continuation prompt preserving saved state."""
        return build_lifecycle_resume_prompt(self)

    def to_task_snapshot(self) -> task_records.TaskSnapshot:
        return to_task_snapshot(self)


@dataclass(frozen=True, slots=True)
class BoundaryResult:
    """Safe-boundary outcome and the state it left the task in."""

    decision: BoundaryDecision
    state: LifecycleState
    snapshot: LifecycleSnapshot
    capacity: CapacityStatus | None = None


@dataclass(slots=True)
class _Entry:
    slug: str
    owner_id: str
    task_id: str | None
    goal: str
    state: LifecycleState
    pause_requested: bool
    cancel_requested: bool
    progress: list[str]
    checkpoint: str | None
    artifacts: list[dict[str, Any]]
    created_at: str
    updated_at: str
    finished_at: str | None = None
    resume_count: int = 0
    capacity_wait_count: int = 0
    capacity_reason: str | None = None
    error: str | None = None

    def snapshot(self) -> LifecycleSnapshot:
        return LifecycleSnapshot(
            slug=self.slug,
            owner_id=self.owner_id,
            task_id=self.task_id,
            state=self.state,
            goal=self.goal,
            progress=tuple(self.progress),
            checkpoint=self.checkpoint,
            artifacts=tuple(dict(item) for item in self.artifacts),
            pause_requested=self.pause_requested,
            cancel_requested=self.cancel_requested,
            resume_count=self.resume_count,
            capacity_wait_count=self.capacity_wait_count,
            capacity_reason=self.capacity_reason,
            error=self.error,
            created_at=self.created_at,
            updated_at=self.updated_at,
            finished_at=self.finished_at,
        )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_text(value: str) -> str:
    return value.strip()[:_MAX_TEXT]


def _copy_artifacts(artifacts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    copied: list[dict[str, Any]] = []
    for item in artifacts:
        if not isinstance(item, Mapping):
            raise TypeError("artifact entries must be mappings")
        copied.append(dict(item))
    return copied


def _merge_artifacts(
    existing: list[dict[str, Any]], incoming: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    merged = [dict(item) for item in existing]
    index_by_path: dict[str, int] = {}
    for idx, item in enumerate(merged):
        path = item.get("path")
        if isinstance(path, str) and path:
            index_by_path[path] = idx
    for raw in incoming:
        if not isinstance(raw, Mapping):
            raise TypeError("artifact entries must be mappings")
        item = dict(raw)
        path = item.get("path")
        if isinstance(path, str) and path in index_by_path:
            merged[index_by_path[path]] = item
        else:
            if isinstance(path, str) and path:
                index_by_path[path] = len(merged)
            merged.append(item)
    return merged


def durable_status(state: LifecycleState | str) -> str:
    """Map a lifecycle state to the existing ``tasks.status`` values."""
    if not isinstance(state, LifecycleState):
        state = LifecycleState(state)
    return _DURABLE_STATUS[state]


def to_task_snapshot(snapshot: LifecycleSnapshot) -> task_records.TaskSnapshot:
    """Build the ``task_records`` snapshot shape for recovery helpers."""
    return task_records.TaskSnapshot(
        task_id=snapshot.task_id or snapshot.slug,
        chat_id=snapshot.owner_id,
        goal=snapshot.goal,
        status=snapshot.durable_status,
        progress=snapshot.progress,
        partial=False,
        artifacts=snapshot.artifacts,
        error=snapshot.error,
        cancel_requested=snapshot.cancel_requested,
    )


def build_lifecycle_resume_prompt(snapshot: LifecycleSnapshot) -> str:
    """Build a resume prompt using the shared recovery prompt builder."""
    prompt = task_recovery.build_resume_prompt(to_task_snapshot(snapshot))
    if snapshot.checkpoint:
        lines = prompt.splitlines()
        lines[-1:-1] = ["", f"Resume checkpoint: {snapshot.checkpoint}"]
        prompt = "\n".join(lines)
    return prompt


def record_metadata(snapshot: LifecycleSnapshot) -> dict[str, Any]:
    """Return durable-record JSON metadata for the lifecycle snapshot.

    ``waiting_capacity`` maps onto durable ``running`` because the existing
    ``tasks.status`` check constraint has no such value; the lifecycle state is
    carried in the plan metadata for the lead to persist via
    :mod:`apps.task_records`.
    """
    return {
        "schema": task_records.TASK_SCHEMA,
        "task_id": snapshot.task_id or snapshot.slug,
        "status": snapshot.durable_status,
        "lifecycle_state": snapshot.state.value,
        "progress": list(snapshot.progress),
        "checkpoint": snapshot.checkpoint,
        "artifacts": [dict(item) for item in snapshot.artifacts],
        "cancel_requested": snapshot.cancel_requested,
        "capacity_reason": snapshot.capacity_reason,
    }


def _probe_capacity(callback: CapacityCallback | None) -> CapacityStatus:
    if callback is None:
        return CapacityStatus(True)
    try:
        result = callback()
    except Exception as exc:
        return CapacityStatus(False, f"capacity_probe_error:{type(exc).__name__}")
    if isinstance(result, CapacityStatus):
        return result
    return CapacityStatus(bool(result))


class TaskLifecycleManager:
    """Thread/async-safe, owner-scoped task lifecycle state machine."""

    def __init__(self, *, capacity_check: CapacityCallback | None = None) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
        self._capacity_check = capacity_check

    @property
    def capacity_check(self) -> CapacityCallback | None:
        with self._lock:
            return self._capacity_check

    def set_capacity_check(self, callback: CapacityCallback | None) -> None:
        with self._lock:
            self._capacity_check = callback

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for entry in self._entries.values() if entry.state not in TERMINAL_STATES)

    def __len__(self) -> int:
        return self.active_count

    def _lookup(self, slug: str | None, owner_id: str | None) -> _Entry | None:
        clean_slug = _clean(slug)
        clean_owner = _clean(owner_id)
        if not clean_slug or not clean_owner:
            return None
        entry = self._entries.get(clean_slug)
        if entry is None or entry.owner_id != clean_owner:
            return None
        return entry

    def _apply_transition(
        self, entry: _Entry, target: LifecycleState, *, reason: str | None = None
    ) -> None:
        current = entry.state
        if target not in _ALLOWED_TRANSITIONS[current]:
            raise IllegalTransitionError(
                f"illegal lifecycle transition {current.value} -> {target.value}"
            )
        entry.state = target
        now = _now_iso()
        entry.updated_at = now
        if target is LifecycleState.PAUSING:
            entry.pause_requested = True
        elif target in (
            LifecycleState.RUNNING,
            LifecycleState.PAUSED,
            LifecycleState.RESUMING,
            LifecycleState.WAITING_CAPACITY,
        ):
            entry.pause_requested = False
        if target is LifecycleState.RESUMING:
            entry.resume_count += 1
            entry.capacity_reason = None
        if target is LifecycleState.WAITING_CAPACITY:
            entry.capacity_wait_count += 1
        if target is LifecycleState.CANCELLING:
            entry.cancel_requested = True
            entry.pause_requested = False
        if target in TERMINAL_STATES:
            entry.finished_at = now
            if target is LifecycleState.CANCELLED:
                entry.cancel_requested = True
                entry.pause_requested = False
            elif target is LifecycleState.FAILED:
                if reason is not None and _clean(reason):
                    entry.error = _clean(reason)[:1000]
            elif target is LifecycleState.COMPLETED:
                entry.pause_requested = False

    def enqueue(
        self,
        slug: str,
        owner_id: str,
        *,
        task_id: str | None = None,
        goal: str = "",
        checkpoint: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
        progress: Iterable[str] = (),
    ) -> LifecycleSnapshot:
        """Create a task in ``queued`` state; duplicate slugs are rejected."""
        clean_slug = _clean(slug)
        clean_owner = _clean(owner_id)
        if not clean_slug:
            raise ValueError("slug must not be empty")
        if not clean_owner:
            raise ValueError("owner_id must not be empty")
        copied_artifacts = _copy_artifacts(artifacts)
        copied_progress = [
            cleaned for item in progress if (cleaned := _clean_text(item))
        ][-_MAX_PROGRESS:]
        now = _now_iso()
        with self._lock:
            if clean_slug in self._entries:
                raise task_control.DuplicateTaskError(
                    f"task already registered: {clean_slug}"
                )
            entry = _Entry(
                slug=clean_slug,
                owner_id=clean_owner,
                task_id=task_id,
                goal=goal.strip()[:_MAX_GOAL],
                state=LifecycleState.QUEUED,
                pause_requested=False,
                cancel_requested=False,
                progress=copied_progress,
                checkpoint=_clean(checkpoint) or None,
                artifacts=copied_artifacts,
                created_at=now,
                updated_at=now,
            )
            self._entries[clean_slug] = entry
            return entry.snapshot()

    def register_running(
        self,
        slug: str,
        owner_id: str,
        *,
        task_id: str | None = None,
        goal: str = "",
        checkpoint: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
        progress: Iterable[str] = (),
    ) -> LifecycleSnapshot:
        """Convenience: enqueue and immediately start a running task."""
        snapshot = self.enqueue(
            slug,
            owner_id,
            task_id=task_id,
            goal=goal,
            checkpoint=checkpoint,
            artifacts=artifacts,
            progress=progress,
        )
        return self.start(snapshot.slug, owner_id)

    def restore(
        self,
        snapshot: task_records.TaskSnapshot,
        *,
        owner_id: str,
        checkpoint: str | None = None,
        state: LifecycleState = LifecycleState.QUEUED,
    ) -> LifecycleSnapshot:
        """Adopt a non-terminal durable snapshot into the lifecycle."""
        clean_owner = _clean(owner_id)
        if not clean_owner:
            raise ValueError("owner_id must not be empty")
        if snapshot.status in task_records.TERMINAL:
            raise ValueError(f"cannot restore terminal task (status={snapshot.status})")
        if state not in (LifecycleState.QUEUED, LifecycleState.PAUSED):
            raise ValueError("restored task must start queued or paused")
        slug = snapshot.task_id
        if not _clean(slug):
            raise ValueError("snapshot task_id must not be empty")
        if snapshot.cancel_requested:
            initial_state = LifecycleState.CANCELLING
        else:
            initial_state = state
        copied_artifacts = _copy_artifacts(snapshot.artifacts)
        copied_progress = [
            cleaned for item in snapshot.progress if (cleaned := _clean_text(item))
        ][-_MAX_PROGRESS:]
        now = _now_iso()
        with self._lock:
            if slug in self._entries:
                raise task_control.DuplicateTaskError(f"task already registered: {slug}")
            entry = _Entry(
                slug=slug,
                owner_id=clean_owner,
                task_id=snapshot.task_id,
                goal=snapshot.goal.strip()[:_MAX_GOAL],
                state=initial_state,
                pause_requested=initial_state is LifecycleState.PAUSED,
                cancel_requested=snapshot.cancel_requested,
                progress=copied_progress,
                checkpoint=_clean(checkpoint) or None,
                artifacts=copied_artifacts,
                created_at=now,
                updated_at=now,
                error=snapshot.error,
            )
            self._entries[slug] = entry
            return entry.snapshot()

    def start(self, slug: str, owner_id: str) -> LifecycleSnapshot:
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.state is not LifecycleState.QUEUED:
                raise IllegalTransitionError(
                    f"cannot start task in state {entry.state.value}"
                )
            self._apply_transition(entry, LifecycleState.RUNNING)
            return entry.snapshot()

    def transition(
        self,
        slug: str,
        owner_id: str,
        target: LifecycleState | str,
        *,
        reason: str | None = None,
    ) -> LifecycleSnapshot:
        """Apply an explicit transition; illegal moves raise ``IllegalTransitionError``."""
        target_state = (
            target if isinstance(target, LifecycleState) else LifecycleState(target)
        )
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.cancel_requested and target_state not in (
                LifecycleState.CANCELLING,
                LifecycleState.CANCELLED,
            ):
                raise IllegalTransitionError("cancellation precedence cannot be overridden")
            self._apply_transition(entry, target_state, reason=reason)
            return entry.snapshot()

    def request_pause(self, slug: str, owner_id: str) -> bool:
        """Request a pause at the next safe boundary (idempotent)."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.state in (LifecycleState.PAUSING, LifecycleState.PAUSED):
                return True
            if entry.state not in (LifecycleState.RUNNING, LifecycleState.RESUMING):
                return False
            self._apply_transition(entry, LifecycleState.PAUSING)
            return True

    def acknowledge_pause(self, slug: str, owner_id: str) -> bool:
        """Worker confirms it reached a safe boundary and is now paused."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return False
            if entry.state is LifecycleState.PAUSED:
                return True
            if entry.state is not LifecycleState.PAUSING:
                return False
            self._apply_transition(entry, LifecycleState.PAUSED)
            return True

    def request_resume(self, slug: str, owner_id: str) -> bool:
        """Resume a paused task, or a capacity-waiting task when capacity returns."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return False
            if entry.state is LifecycleState.PAUSING:
                self._apply_transition(entry, LifecycleState.RUNNING)
                return True
            if entry.state is LifecycleState.PAUSED:
                self._apply_transition(entry, LifecycleState.RESUMING)
                return True
            if entry.state is LifecycleState.RESUMING:
                return True
            if entry.state is not LifecycleState.WAITING_CAPACITY:
                return False
            probe = self._capacity_check
        status = _probe_capacity(probe)
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return False
            if entry.state is not LifecycleState.WAITING_CAPACITY:
                return entry.state in (
                    LifecycleState.RESUMING,
                    LifecycleState.RUNNING,
                )
            if not status.available:
                entry.capacity_reason = status.reason or "capacity_unavailable"
                entry.updated_at = _now_iso()
                return False
            self._apply_transition(entry, LifecycleState.RESUMING)
            return True

    def acknowledge_resume(self, slug: str, owner_id: str) -> bool:
        """Worker confirms it actually started executing again."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return False
            if entry.state is not LifecycleState.RESUMING:
                return False
            self._apply_transition(entry, LifecycleState.RUNNING)
            return True

    def resume_ready(self, owner_id: str) -> tuple[LifecycleSnapshot, ...]:
        """Resume every owner task waiting for capacity when capacity is back."""
        clean_owner = _clean(owner_id)
        if not clean_owner:
            return ()
        with self._lock:
            waiting = sorted(
                slug
                for slug, entry in self._entries.items()
                if entry.owner_id == clean_owner
                and entry.state is LifecycleState.WAITING_CAPACITY
            )
        resumed: list[LifecycleSnapshot] = []
        for slug in waiting:
            if self.request_resume(slug, clean_owner):
                snap = self.snapshot(slug, clean_owner)
                if snap is not None:
                    resumed.append(snap)
        return tuple(resumed)

    def request_cancel(self, slug: str, owner_id: str) -> bool:
        """Request cancellation; cancel is sticky and wins over pause/resume."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.state is LifecycleState.CANCELLED:
                return True
            if entry.state in TERMINAL_STATES:
                return False
            if entry.state is LifecycleState.CANCELLING:
                entry.cancel_requested = True
                entry.pause_requested = False
                entry.updated_at = _now_iso()
                return True
            self._apply_transition(entry, LifecycleState.CANCELLING)
            return True

    def acknowledge_cancel(self, slug: str, owner_id: str) -> bool:
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if not entry.cancel_requested and entry.state is not LifecycleState.CANCELLING:
                return False
            self._apply_transition(entry, LifecycleState.CANCELLED)
            return True

    def finalize(
        self,
        slug: str,
        owner_id: str,
        outcome: LifecycleState | str,
        *,
        reason: str | None = None,
    ) -> LifecycleSnapshot | None:
        """Finish a task as completed/failed/cancelled.

        Cancellation precedence means a pending cancel always resolves to
        ``cancelled`` even when the caller reports completion or failure.
        """
        target = outcome if isinstance(outcome, LifecycleState) else LifecycleState(outcome)
        if target not in TERMINAL_STATES:
            raise IllegalTransitionError(
                f"finalize requires a terminal state, got {target.value!r}"
            )
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return None
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                resolved = LifecycleState.CANCELLED
            else:
                resolved = target
            self._apply_transition(entry, resolved, reason=reason)
            return entry.snapshot()

    def complete(self, slug: str, owner_id: str) -> LifecycleSnapshot | None:
        return self.finalize(slug, owner_id, LifecycleState.COMPLETED)

    def fail(
        self, slug: str, owner_id: str, reason: str = "task_failed"
    ) -> LifecycleSnapshot | None:
        return self.finalize(slug, owner_id, LifecycleState.FAILED, reason=reason)

    def snapshot(self, slug: str, owner_id: str) -> LifecycleSnapshot | None:
        """Return an owner-scoped snapshot, or ``None`` if unknown/unowned."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            return entry.snapshot() if entry is not None else None

    def snapshot_all(self, owner_id: str) -> tuple[LifecycleSnapshot, ...]:
        """Return snapshots for one owner only, ordered by slug."""
        clean_owner = _clean(owner_id)
        if not clean_owner:
            return ()
        with self._lock:
            return tuple(
                self._entries[slug].snapshot()
                for slug in sorted(self._entries)
                if self._entries[slug].owner_id == clean_owner
            )

    def discard(self, slug: str, owner_id: str) -> bool:
        """Remove a terminal snapshot from memory; active tasks are never dropped."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None or entry.state not in TERMINAL_STATES:
                return False
            self._entries.pop(entry.slug, None)
            return True

    def _record_optional_locked(
        self,
        entry: _Entry,
        *,
        progress: str | Iterable[str] | None = None,
        checkpoint: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        changed = False
        if isinstance(progress, str):
            text = _clean_text(progress)
            if text:
                entry.progress.append(text)
                del entry.progress[:-_MAX_PROGRESS]
                changed = True
        elif progress is not None:
            for item in progress:
                text = _clean_text(item)
                if text:
                    entry.progress.append(text)
                    changed = True
            if changed:
                del entry.progress[:-_MAX_PROGRESS]
        if checkpoint is not None:
            entry.checkpoint = _clean(checkpoint) or None
            changed = True
        if artifacts:
            incoming = _copy_artifacts(artifacts)
            entry.artifacts = _merge_artifacts(entry.artifacts, incoming)
            changed = True
        if changed:
            entry.updated_at = _now_iso()

    def record_progress(self, slug: str, owner_id: str, text: str) -> bool:
        clean_text = _clean_text(text)
        if not clean_text:
            return False
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            entry.progress.append(clean_text)
            del entry.progress[:-_MAX_PROGRESS]
            entry.updated_at = _now_iso()
            return True

    def record_checkpoint(self, slug: str, owner_id: str, path: str | None) -> bool:
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            entry.checkpoint = _clean(path) or None
            entry.updated_at = _now_iso()
            return True

    def record_artifacts(
        self, slug: str, owner_id: str, artifacts: Iterable[Mapping[str, Any]]
    ) -> bool:
        incoming = _copy_artifacts(artifacts)
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            entry.artifacts = _merge_artifacts(entry.artifacts, incoming)
            entry.updated_at = _now_iso()
            return True

    def decision(self, slug: str, owner_id: str) -> BoundaryDecision:
        """Read-only control decision; raises ``TaskNotFoundError`` if unowned."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.state is LifecycleState.QUEUED or entry.state in TERMINAL_STATES:
                raise IllegalTransitionError(
                    f"no boundary decision in state {entry.state.value}"
                )
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return BoundaryDecision.CANCEL
            if entry.state is LifecycleState.WAITING_CAPACITY:
                return BoundaryDecision.WAIT_CAPACITY
            if entry.pause_requested or entry.state in (
                LifecycleState.PAUSING,
                LifecycleState.PAUSED,
            ):
                return BoundaryDecision.PAUSE
            return BoundaryDecision.CONTINUE

    def check_boundary(
        self,
        slug: str,
        owner_id: str,
        *,
        checkpoint: str | None = None,
        progress: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
    ) -> BoundaryResult:
        """Apply a safe-boundary decision for a running worker.

        Cancel and pause are checked before capacity. When the capacity
        callback reports no budget, the optional checkpoint/progress/artifacts
        are recorded and the task moves to ``waiting_capacity`` instead of
        failing. No process is interrupted; the worker stops at this boundary.
        """
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.state is LifecycleState.QUEUED or entry.state in TERMINAL_STATES:
                raise IllegalTransitionError(
                    f"boundary check requires a running task (state={entry.state.value})"
                )
            self._record_optional_locked(
                entry, progress=progress, checkpoint=checkpoint, artifacts=artifacts
            )
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return BoundaryResult(
                    BoundaryDecision.CANCEL, entry.state, entry.snapshot()
                )
            if entry.state is LifecycleState.WAITING_CAPACITY:
                return BoundaryResult(
                    BoundaryDecision.WAIT_CAPACITY, entry.state, entry.snapshot()
                )
            if entry.pause_requested or entry.state in (
                LifecycleState.PAUSING,
                LifecycleState.PAUSED,
            ):
                return BoundaryResult(
                    BoundaryDecision.PAUSE, entry.state, entry.snapshot()
                )
            if entry.state not in (
                LifecycleState.RUNNING,
                LifecycleState.RESUMING,
            ):
                raise IllegalTransitionError(
                    f"boundary check requires a running task (state={entry.state.value})"
                )
            probe = self._capacity_check
        status = _probe_capacity(probe)
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.state is LifecycleState.QUEUED or entry.state in TERMINAL_STATES:
                raise IllegalTransitionError(
                    f"boundary check requires a running task (state={entry.state.value})"
                )
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return BoundaryResult(
                    BoundaryDecision.CANCEL, entry.state, entry.snapshot(), status
                )
            if entry.state is LifecycleState.WAITING_CAPACITY:
                return BoundaryResult(
                    BoundaryDecision.WAIT_CAPACITY,
                    entry.state,
                    entry.snapshot(),
                    status,
                )
            if entry.pause_requested or entry.state in (
                LifecycleState.PAUSING,
                LifecycleState.PAUSED,
            ):
                return BoundaryResult(
                    BoundaryDecision.PAUSE, entry.state, entry.snapshot(), status
                )
            if entry.state not in (
                LifecycleState.RUNNING,
                LifecycleState.RESUMING,
            ):
                raise IllegalTransitionError(
                    f"boundary check requires a running task (state={entry.state.value})"
                )
            if not status.available:
                entry.capacity_reason = status.reason or "capacity_unavailable"
                self._apply_transition(entry, LifecycleState.WAITING_CAPACITY)
                return BoundaryResult(
                    BoundaryDecision.WAIT_CAPACITY,
                    entry.state,
                    entry.snapshot(),
                    status,
                )
            return BoundaryResult(
                BoundaryDecision.CONTINUE, entry.state, entry.snapshot(), status
            )

    def pause_for_capacity(
        self,
        slug: str,
        owner_id: str,
        *,
        checkpoint: str | None = None,
        progress: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
        reason: str = "capacity_unavailable",
    ) -> LifecycleSnapshot:
        """Checkpoint and move to ``waiting_capacity`` without failing."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise task_control.TaskNotFoundError("task not found for this owner")
            if entry.state is LifecycleState.QUEUED or entry.state in TERMINAL_STATES:
                raise IllegalTransitionError(
                    f"cannot wait for capacity in state {entry.state.value}"
                )
            self._record_optional_locked(
                entry, progress=progress, checkpoint=checkpoint, artifacts=artifacts
            )
            if entry.cancel_requested or entry.state is LifecycleState.CANCELLING:
                return entry.snapshot()
            if entry.state is LifecycleState.WAITING_CAPACITY:
                entry.capacity_reason = reason
                entry.updated_at = _now_iso()
                return entry.snapshot()
            if entry.state not in (
                LifecycleState.RUNNING,
                LifecycleState.RESUMING,
            ):
                raise IllegalTransitionError(
                    f"cannot wait for capacity in state {entry.state.value}"
                )
            entry.capacity_reason = reason
            self._apply_transition(entry, LifecycleState.WAITING_CAPACITY)
            return entry.snapshot()


async def sync_checkpoint(deps: Deps, snapshot: LifecycleSnapshot) -> bool:
    """Caller-invoked adapter: persist the checkpoint through task_records."""
    if not snapshot.checkpoint:
        return False
    await task_records.set_checkpoint(
        deps, snapshot.task_id or snapshot.slug, Path(snapshot.checkpoint)
    )
    return True


async def sync_terminal(
    deps: Deps,
    snapshot: LifecycleSnapshot,
    *,
    summary: str = "",
    error: str = "",
) -> bool:
    """Caller-invoked adapter: mirror a terminal state into task_records.

    Returns ``False`` for non-terminal snapshots without writing anything.
    """
    task_id = snapshot.task_id or snapshot.slug
    if snapshot.state is LifecycleState.COMPLETED:
        await task_records.mark_succeeded(
            deps, task_id, summary or "task completed", snapshot.artifacts
        )
        return True
    if snapshot.state is LifecycleState.FAILED:
        await task_records.mark_failed(
            deps, task_id, error or snapshot.error or "task_failed"
        )
        return True
    if snapshot.state is LifecycleState.CANCELLED:
        await task_records.mark_cancelled(deps, task_id)
        return True
    return False


__all__ = [
    "TERMINAL_STATES",
    "BoundaryDecision",
    "BoundaryResult",
    "CapacityCallback",
    "CapacityStatus",
    "IllegalTransitionError",
    "LifecycleSnapshot",
    "LifecycleState",
    "TaskLifecycleError",
    "TaskLifecycleManager",
    "build_lifecycle_resume_prompt",
    "durable_status",
    "record_metadata",
    "sync_checkpoint",
    "sync_terminal",
    "to_task_snapshot",
]
