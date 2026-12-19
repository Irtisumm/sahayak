"""In-process runtime controls for Phase 7A active tasks.

This module is the live control plane that sits next to the durable record
store in :mod:`apps.task_records`. It keeps an owner-scoped, thread/async-safe
map of currently registered task slugs to an optional caller handle and their
control state, enforces a bounded number of concurrently active tasks, and
exposes pause/resume/cancel flags plus a decision helper that a running worker
checks at safe boundaries.

Nothing here kills a process or touches the database. A ``pause`` decision
means "stop at the next safe boundary and wait"; a ``cancel`` decision means
"stop further side effects and preserve already-verified artifacts/checkpoint".
The worker remains responsible for acknowledging a pause and for persisting
the final outcome and verified artifacts through :mod:`apps.task_records`.

Design notes:
- All public methods are synchronous and short; they are safe to call from
  both worker threads and the asyncio event loop without blocking it.
- Internal state is guarded by a re-entrant lock. No callback or handle method
  is ever invoked while the lock is held.
- Owner checks are fail-closed and do not distinguish "missing" from "owned by
  someone else" so one owner cannot probe another owner's tasks.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

DEFAULT_MAX_CONCURRENT = 2
_MAX_PROGRESS = 40
_MAX_TEXT = 2000

STATUS_RUNNING = "running"
STATUS_PAUSING = "pausing"
STATUS_PAUSED = "paused"
STATUS_CANCELLING = "cancelling"

_LIVE_STATUSES = frozenset(
    {STATUS_RUNNING, STATUS_PAUSING, STATUS_PAUSED, STATUS_CANCELLING}
)
_PAUSED_STATUSES = frozenset({STATUS_PAUSING, STATUS_PAUSED})
_FINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "paused"})


class TaskControlError(RuntimeError):
    """Base error for task-control contract violations."""


class DuplicateTaskError(TaskControlError):
    """Raised when a slug is already registered."""


class ConcurrencyLimitError(TaskControlError):
    """Raised when registering would exceed the configured concurrency bound."""


class TaskNotFoundError(TaskControlError):
    """Raised when a task is unknown or not owned by the caller."""


class ControlDecision(StrEnum):
    """Decision returned to a worker at a safe boundary."""

    CONTINUE = "continue"
    PAUSE = "pause"
    CANCEL = "cancel"


@dataclass(frozen=True, slots=True)
class TaskControlSnapshot:
    """Immutable, handle-free view of an active task for owner status."""

    slug: str
    owner_id: str
    task_id: str | None
    status: str
    pause_requested: bool
    cancel_requested: bool
    goal: str
    progress: tuple[str, ...]
    checkpoint: str | None
    artifacts: tuple[dict[str, Any], ...]
    created_at: str
    updated_at: str


@dataclass(slots=True)
class _Entry:
    slug: str
    owner_id: str
    task_id: str | None
    handle: Any
    status: str
    pause_requested: bool
    cancel_requested: bool
    goal: str
    progress: list[str]
    checkpoint: str | None
    artifacts: list[dict[str, Any]]
    created_at: str
    updated_at: str

    def snapshot(self) -> TaskControlSnapshot:
        return TaskControlSnapshot(
            slug=self.slug,
            owner_id=self.owner_id,
            task_id=self.task_id,
            status=self.status,
            pause_requested=self.pause_requested,
            cancel_requested=self.cancel_requested,
            goal=self.goal,
            progress=tuple(self.progress),
            checkpoint=self.checkpoint,
            artifacts=tuple(dict(item) for item in self.artifacts),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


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


class ActiveTaskRegistry:
    """Thread/async-safe registry of active in-process tasks."""

    def __init__(self, max_concurrent: int = DEFAULT_MAX_CONCURRENT) -> None:
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int):
            raise ValueError("max_concurrent must be a positive integer")
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self._max_concurrent = max_concurrent
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def available_slots(self) -> int:
        with self._lock:
            return max(0, self._max_concurrent - len(self._entries))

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

    def register(
        self,
        slug: str,
        owner_id: str,
        *,
        handle: Any = None,
        task_id: str | None = None,
        goal: str = "",
        checkpoint: str | None = None,
        artifacts: Iterable[Mapping[str, Any]] = (),
    ) -> TaskControlSnapshot:
        """Register an active task and occupy one bounded concurrency slot.

        Raises ``DuplicateTaskError`` if the slug is already registered, and
        ``ConcurrencyLimitError`` if no slot is free.
        """
        clean_slug = _clean(slug)
        clean_owner = _clean(owner_id)
        if not clean_slug:
            raise ValueError("slug must not be empty")
        if not clean_owner:
            raise ValueError("owner_id must not be empty")
        clean_checkpoint = _clean(checkpoint) or None
        copied_artifacts = _copy_artifacts(artifacts)
        now = _now_iso()
        with self._lock:
            if clean_slug in self._entries:
                raise DuplicateTaskError(f"task already registered: {clean_slug}")
            if len(self._entries) >= self._max_concurrent:
                raise ConcurrencyLimitError(
                    f"concurrency limit reached ({self._max_concurrent})"
                )
            entry = _Entry(
                slug=clean_slug,
                owner_id=clean_owner,
                task_id=task_id,
                handle=handle,
                status=STATUS_RUNNING,
                pause_requested=False,
                cancel_requested=False,
                goal=goal.strip()[:8000],
                progress=[],
                checkpoint=clean_checkpoint,
                artifacts=copied_artifacts,
                created_at=now,
                updated_at=now,
            )
            self._entries[clean_slug] = entry
            return entry.snapshot()

    def unregister(
        self,
        slug: str,
        owner_id: str,
        *,
        final_status: str | None = None,
    ) -> TaskControlSnapshot | None:
        """Remove a task, release its slot and return its final snapshot.

        ``final_status`` must be one of ``completed``, ``failed``, ``cancelled``
        or ``paused``. When omitted, a cancel request yields ``cancelled``, a
        pause state yields ``paused`` (never a false success), otherwise
        ``completed``. Recorded artifacts and checkpoint are preserved in the
        returned snapshot so the caller can persist them.
        """
        clean_slug = _clean(slug)
        clean_owner = _clean(owner_id)
        if final_status is not None and final_status not in _FINAL_STATUSES:
            raise ValueError(f"invalid final_status: {final_status!r}")
        with self._lock:
            entry = self._lookup(clean_slug, clean_owner)
            if entry is None:
                return None
            if final_status is None:
                if entry.cancel_requested or entry.status == STATUS_CANCELLING:
                    resolved = "cancelled"
                elif entry.pause_requested or entry.status in _PAUSED_STATUSES:
                    resolved = "paused"
                else:
                    resolved = "completed"
            else:
                resolved = final_status
            entry.status = resolved
            entry.updated_at = _now_iso()
            snapshot = entry.snapshot()
            self._entries.pop(entry.slug, None)
            return snapshot

    def get_handle(self, slug: str, owner_id: str) -> Any | None:
        with self._lock:
            entry = self._lookup(slug, owner_id)
            return entry.handle if entry is not None else None

    def set_handle(self, slug: str, owner_id: str, handle: Any) -> bool:
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            entry.handle = handle
            entry.updated_at = _now_iso()
            return True

    def snapshot(self, slug: str, owner_id: str) -> TaskControlSnapshot | None:
        """Return an owner-scoped snapshot, or ``None`` if unknown/unowned."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            return entry.snapshot() if entry is not None else None

    def snapshot_all(self, owner_id: str) -> tuple[TaskControlSnapshot, ...]:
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

    def record_progress(self, slug: str, owner_id: str, text: str) -> bool:
        clean_text = text.strip()[:_MAX_TEXT]
        if not clean_text:
            return False
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            entry.progress.append(clean_text)
            if len(entry.progress) > _MAX_PROGRESS:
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

    def request_pause(self, slug: str, owner_id: str) -> bool:
        """Request a pause at the next safe boundary (idempotent)."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.status == STATUS_CANCELLING:
                return False
            if entry.status in _PAUSED_STATUSES:
                return True
            entry.pause_requested = True
            entry.status = STATUS_PAUSING
            entry.updated_at = _now_iso()
            return True

    def acknowledge_pause(self, slug: str, owner_id: str) -> bool:
        """Worker confirms it reached a safe boundary and is now paused."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.status == STATUS_CANCELLING:
                return False
            if not entry.pause_requested and entry.status not in _PAUSED_STATUSES:
                return False
            entry.pause_requested = False
            entry.status = STATUS_PAUSED
            entry.updated_at = _now_iso()
            return True

    def request_resume(self, slug: str, owner_id: str) -> bool:
        """Clear a pause request/state; false when not paused or cancelling."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested or entry.status == STATUS_CANCELLING:
                return False
            if not entry.pause_requested and entry.status not in _PAUSED_STATUSES:
                return False
            entry.pause_requested = False
            entry.status = STATUS_RUNNING
            entry.updated_at = _now_iso()
            return True

    def request_cancel(self, slug: str, owner_id: str) -> bool:
        """Request cancellation; cancel always overrides pause (idempotent)."""
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                return False
            if entry.cancel_requested and entry.status == STATUS_CANCELLING:
                return True
            entry.cancel_requested = True
            entry.pause_requested = False
            entry.status = STATUS_CANCELLING
            entry.updated_at = _now_iso()
            return True

    def decision(self, slug: str, owner_id: str) -> ControlDecision:
        """Return the control decision a worker should apply at a boundary.

        Raises ``TaskNotFoundError`` for unknown slugs and for tasks owned by
        another owner, so existence is not disclosed.
        """
        with self._lock:
            entry = self._lookup(slug, owner_id)
            if entry is None:
                raise TaskNotFoundError("task not found for this owner")
            if entry.cancel_requested or entry.status == STATUS_CANCELLING:
                return ControlDecision.CANCEL
            if entry.pause_requested or entry.status in _PAUSED_STATUSES:
                return ControlDecision.PAUSE
            return ControlDecision.CONTINUE


def check_control(
    registry: ActiveTaskRegistry, slug: str, owner_id: str
) -> ControlDecision:
    """Module-level boundary helper; never kills or interrupts a process."""
    return registry.decision(slug, owner_id)


__all__ = [
    "DEFAULT_MAX_CONCURRENT",
    "ActiveTaskRegistry",
    "ConcurrencyLimitError",
    "ControlDecision",
    "DuplicateTaskError",
    "TaskControlError",
    "TaskControlSnapshot",
    "TaskNotFoundError",
    "check_control",
]
