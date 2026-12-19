"""Phase 7A task lifecycle tests (in-memory state machine, no DB writes or process kill)."""

from __future__ import annotations

import pytest

from apps import task_control, task_records
from apps.task_lifecycle import (
    BoundaryDecision,
    CapacityStatus,
    IllegalTransitionError,
    LifecycleState,
    TaskLifecycleManager,
    durable_status,
    record_metadata,
)

OWNER_A = "owner-a"
OWNER_B = "owner-b"
VERIFIED = {"path": "/work/report.md", "size": 42, "sha256": "a" * 64, "verified": True}
UNVERIFIED = {"path": "/work/scratch.html", "size": 10, "sha256": "b" * 64, "verified": False}


def test_pause_at_safe_boundary_preserves_state() -> None:
    manager = TaskLifecycleManager()
    queued = manager.enqueue(
        "task-pause",
        OWNER_A,
        task_id="tid-1",
        goal="prepare a report",
        checkpoint="/work/old.json",
        progress=["fetched sources"],
        artifacts=[VERIFIED],
    )
    assert queued.state is LifecycleState.QUEUED
    assert queued.durable_status == "queued"
    assert queued.pause_requested is False

    running = manager.start("task-pause", OWNER_A)
    assert running.state is LifecycleState.RUNNING
    assert manager.decision("task-pause", OWNER_A) is BoundaryDecision.CONTINUE

    assert manager.request_pause("task-pause", OWNER_A) is True
    assert manager.request_pause("task-pause", OWNER_A) is True  # idempotent
    pausing = manager.snapshot("task-pause", OWNER_A)
    assert pausing is not None
    assert pausing.state is LifecycleState.PAUSING
    assert pausing.pause_requested is True

    boundary = manager.check_boundary(
        "task-pause",
        OWNER_A,
        checkpoint="/work/pause.json",
        progress="paused at safe boundary",
        artifacts=[{"path": "/work/partial.md", "size": 5, "sha256": "c" * 64, "verified": True}],
    )
    assert boundary.decision is BoundaryDecision.PAUSE
    assert boundary.decision.control_decision is task_control.ControlDecision.PAUSE
    assert boundary.state is LifecycleState.PAUSING
    assert boundary.snapshot.checkpoint == "/work/pause.json"
    assert boundary.snapshot.progress == ("fetched sources", "paused at safe boundary")
    assert [item["path"] for item in boundary.snapshot.artifacts] == [
        "/work/report.md",
        "/work/partial.md",
    ]

    assert manager.acknowledge_pause("task-pause", OWNER_A) is True
    paused = manager.snapshot("task-pause", OWNER_A)
    assert paused is not None
    assert paused.state is LifecycleState.PAUSED
    assert paused.pause_requested is False
    assert manager.acknowledge_pause("task-pause", OWNER_A) is True  # idempotent
    assert manager.decision("task-pause", OWNER_A) is BoundaryDecision.PAUSE
    assert manager.check_boundary("task-pause", OWNER_A).decision is BoundaryDecision.PAUSE


def test_resume_preserves_state_and_builds_resume_prompt() -> None:
    manager = TaskLifecycleManager()
    manager.enqueue(
        "task-resume",
        OWNER_A,
        goal="Prepare a source-backed report on solar policy.",
        progress=("collected two sources",),
        artifacts=(VERIFIED, UNVERIFIED),
    )
    manager.start("task-resume", OWNER_A)
    assert manager.record_checkpoint("task-resume", OWNER_A, "/work/resume.json") is True
    assert manager.request_pause("task-resume", OWNER_A) is True
    assert manager.acknowledge_pause("task-resume", OWNER_A) is True
    paused = manager.snapshot("task-resume", OWNER_A)
    assert paused is not None
    assert paused.state is LifecycleState.PAUSED

    prompt = paused.resume_prompt
    assert "Prepare a source-backed report on solar policy." in prompt
    assert "1. collected two sources" in prompt
    assert "/work/report.md" in prompt
    assert "/work/scratch.html" not in prompt
    assert "/work/resume.json" in prompt
    assert "do not repeat" in prompt.casefold()

    assert manager.request_resume("task-resume", OWNER_A) is True
    resuming = manager.snapshot("task-resume", OWNER_A)
    assert resuming is not None
    assert resuming.state is LifecycleState.RESUMING
    assert resuming.resume_count == 1
    assert resuming.pause_requested is False
    assert resuming.progress == paused.progress
    assert resuming.checkpoint == paused.checkpoint
    assert resuming.artifacts == paused.artifacts
    assert resuming.resume_prompt == paused.resume_prompt

    assert manager.acknowledge_resume("task-resume", OWNER_A) is True
    running = manager.snapshot("task-resume", OWNER_A)
    assert running is not None
    assert running.state is LifecycleState.RUNNING
    assert running.resume_count == 1
    assert running.progress == paused.progress
    assert running.checkpoint == paused.checkpoint
    assert running.artifacts == paused.artifacts
    assert manager.check_boundary("task-resume", OWNER_A).decision is BoundaryDecision.CONTINUE

    # Resuming while the pause is still pending cancels the pause request.
    manager.register_running("task-quick", OWNER_A, goal="quick")
    assert manager.request_pause("task-quick", OWNER_A) is True
    assert manager.request_resume("task-quick", OWNER_A) is True
    quick = manager.snapshot("task-quick", OWNER_A)
    assert quick is not None
    assert quick.state is LifecycleState.RUNNING
    assert quick.pause_requested is False
    assert manager.acknowledge_pause("task-quick", OWNER_A) is False
    assert manager.decision("task-quick", OWNER_A) is BoundaryDecision.CONTINUE


def test_cancel_precedence_over_pause_resume_and_capacity() -> None:
    manager = TaskLifecycleManager(capacity_check=lambda: False)
    manager.register_running(
        "task-cancel",
        OWNER_A,
        goal="publish report",
        checkpoint="/work/cp.json",
        artifacts=[VERIFIED],
    )
    assert manager.record_progress("task-cancel", OWNER_A, "halfway") is True
    assert manager.request_pause("task-cancel", OWNER_A) is True

    assert manager.request_cancel("task-cancel", OWNER_A) is True
    cancelling = manager.snapshot("task-cancel", OWNER_A)
    assert cancelling is not None
    assert cancelling.state is LifecycleState.CANCELLING
    assert cancelling.cancel_requested is True
    assert cancelling.pause_requested is False
    boundary = manager.check_boundary("task-cancel", OWNER_A)
    assert boundary.decision is BoundaryDecision.CANCEL
    assert boundary.decision.control_decision is task_control.ControlDecision.CANCEL

    # Cancel is sticky: pause/resume/acknowledge cannot undo it.
    assert manager.request_pause("task-cancel", OWNER_A) is False
    assert manager.request_resume("task-cancel", OWNER_A) is False
    assert manager.acknowledge_pause("task-cancel", OWNER_A) is False
    assert manager.acknowledge_resume("task-cancel", OWNER_A) is False
    assert manager.request_cancel("task-cancel", OWNER_A) is True
    assert manager.decision("task-cancel", OWNER_A) is BoundaryDecision.CANCEL

    # Cancellation during a capacity wait also wins over capacity recovery.
    capacity = {"ok": False}
    waiting_manager = TaskLifecycleManager(capacity_check=lambda: capacity["ok"])
    waiting_manager.register_running("task-cap-cancel", OWNER_A, goal="long task")
    wait = waiting_manager.check_boundary(
        "task-cap-cancel", OWNER_A, checkpoint="/work/wait.json"
    )
    assert wait.decision is BoundaryDecision.WAIT_CAPACITY
    assert waiting_manager.request_cancel("task-cap-cancel", OWNER_A) is True
    capacity["ok"] = True
    assert waiting_manager.request_resume("task-cap-cancel", OWNER_A) is False
    assert (
        waiting_manager.snapshot("task-cap-cancel", OWNER_A).state  # type: ignore[union-attr]
        is LifecycleState.CANCELLING
    )

    # A pending cancel resolves a reported completion to cancelled.
    final = manager.finalize("task-cancel", OWNER_A, LifecycleState.COMPLETED)
    assert final is not None
    assert final.state is LifecycleState.CANCELLED
    assert final.durable_status == "cancelled"
    assert final.finished_at is not None
    assert final.progress == ("halfway",)
    assert final.checkpoint == "/work/cp.json"
    assert final.artifacts == (VERIFIED,)
    assert manager.request_cancel("task-cancel", OWNER_A) is True  # idempotent terminal

    done_manager = TaskLifecycleManager()
    done_manager.register_running("task-done", OWNER_A, goal="done")
    done = done_manager.complete("task-done", OWNER_A)
    assert done is not None and done.state is LifecycleState.COMPLETED
    assert done_manager.request_cancel("task-done", OWNER_A) is False

    queued_manager = TaskLifecycleManager()
    queued_manager.enqueue("task-queued-cancel", OWNER_A, goal="queued")
    assert queued_manager.request_cancel("task-queued-cancel", OWNER_A) is True
    assert queued_manager.acknowledge_cancel("task-queued-cancel", OWNER_A) is True
    assert (
        queued_manager.snapshot("task-queued-cancel", OWNER_A).state  # type: ignore[union-attr]
        is LifecycleState.CANCELLED
    )


def test_capacity_exhaustion_checkpoints_waits_then_resumes() -> None:
    capacity = {"status": CapacityStatus(False, "rolling_budget")}
    manager = TaskLifecycleManager(capacity_check=lambda: capacity["status"])
    manager.register_running(
        "task-cap", OWNER_A, goal="long research", artifacts=[VERIFIED]
    )
    assert manager.record_progress("task-cap", OWNER_A, "step 1") is True

    result = manager.check_boundary(
        "task-cap",
        OWNER_A,
        checkpoint="/work/budget-checkpoint.json",
        progress="checkpoint before budget wait",
        artifacts=[{"path": "/work/part.md", "size": 8, "sha256": "d" * 64, "verified": True}],
    )
    assert result.decision is BoundaryDecision.WAIT_CAPACITY
    assert result.capacity is not None and result.capacity.available is False
    assert result.state is LifecycleState.WAITING_CAPACITY
    snap = result.snapshot
    assert snap.state is LifecycleState.WAITING_CAPACITY
    assert snap.durable_status == "running"
    assert snap.checkpoint == "/work/budget-checkpoint.json"
    assert snap.progress == ("step 1", "checkpoint before budget wait")
    assert [item["path"] for item in snap.artifacts] == ["/work/report.md", "/work/part.md"]
    assert snap.capacity_wait_count == 1
    assert snap.capacity_reason == "rolling_budget"
    assert snap.finished_at is None
    assert snap.cancel_requested is False

    # A second boundary while waiting does not fail, finish or double-count.
    again = manager.check_boundary("task-cap", OWNER_A)
    assert again.decision is BoundaryDecision.WAIT_CAPACITY
    assert again.snapshot.capacity_wait_count == 1
    assert again.snapshot.finished_at is None

    # Resume is refused while capacity is still unavailable.
    assert manager.request_resume("task-cap", OWNER_A) is False
    still_waiting = manager.snapshot("task-cap", OWNER_A)
    assert still_waiting is not None
    assert still_waiting.state is LifecycleState.WAITING_CAPACITY

    # Capacity returns: the preserved checkpoint/state drives a clean resume.
    capacity["status"] = CapacityStatus(True)
    assert manager.request_resume("task-cap", OWNER_A) is True
    resuming = manager.snapshot("task-cap", OWNER_A)
    assert resuming is not None
    assert resuming.state is LifecycleState.RESUMING
    assert resuming.resume_count == 1
    assert resuming.capacity_reason is None
    assert resuming.checkpoint == "/work/budget-checkpoint.json"
    assert resuming.progress == snap.progress
    assert resuming.artifacts == snap.artifacts
    assert "/work/budget-checkpoint.json" in resuming.resume_prompt
    assert "checkpoint before budget wait" in resuming.resume_prompt

    assert manager.acknowledge_resume("task-cap", OWNER_A) is True
    running = manager.snapshot("task-cap", OWNER_A)
    assert running is not None
    assert running.state is LifecycleState.RUNNING
    assert manager.check_boundary("task-cap", OWNER_A).decision is BoundaryDecision.CONTINUE


def test_capacity_probe_failure_waits_and_resume_ready_is_owner_scoped() -> None:
    def broken_probe() -> bool:
        raise RuntimeError("budget ledger unavailable")

    manager = TaskLifecycleManager(capacity_check=broken_probe)
    manager.register_running("task-broken", OWNER_A, goal="continue")
    result = manager.check_boundary(
        "task-broken", OWNER_A, checkpoint="/work/before-broken.json"
    )
    assert result.decision is BoundaryDecision.WAIT_CAPACITY
    assert result.state is LifecycleState.WAITING_CAPACITY
    assert result.snapshot.capacity_reason is not None
    assert result.snapshot.capacity_reason.startswith("capacity_probe_error:")
    assert result.snapshot.finished_at is None
    assert result.snapshot.checkpoint == "/work/before-broken.json"

    # resume_ready scans only the requesting owner's waiting tasks.
    capacity = {"ok": False}
    scoped = TaskLifecycleManager(capacity_check=lambda: capacity["ok"])
    scoped.register_running("task-wait-a", OWNER_A, goal="a")
    scoped.register_running("task-wait-b", OWNER_B, goal="b")
    for slug, owner in (("task-wait-a", OWNER_A), ("task-wait-b", OWNER_B)):
        assert (
            scoped.check_boundary(slug, owner, checkpoint=f"/work/{slug}.json").decision
            is BoundaryDecision.WAIT_CAPACITY
        )
    # While capacity is still unavailable no owner's task is resumed.
    assert scoped.resume_ready(OWNER_B) == ()
    capacity["ok"] = True
    resumed = scoped.resume_ready(OWNER_B)
    assert [snap.slug for snap in resumed] == ["task-wait-b"]
    assert resumed[0].state is LifecycleState.RESUMING
    assert resumed[0].checkpoint == "/work/task-wait-b.json"
    a_snap = scoped.snapshot("task-wait-a", OWNER_A)
    assert a_snap is not None and a_snap.state is LifecycleState.WAITING_CAPACITY
    resumed_a = scoped.resume_ready(OWNER_A)
    assert [snap.slug for snap in resumed_a] == ["task-wait-a"]


def test_illegal_transitions_are_rejected() -> None:
    manager = TaskLifecycleManager()
    with pytest.raises(ValueError):
        manager.enqueue("", OWNER_A)
    with pytest.raises(ValueError):
        manager.enqueue("task-x", "   ")
    manager.enqueue("task-illegal", OWNER_A, goal="test")

    assert manager.acknowledge_pause("task-illegal", OWNER_A) is False
    assert manager.acknowledge_resume("task-illegal", OWNER_A) is False
    assert manager.request_pause("task-illegal", OWNER_A) is False
    assert manager.request_resume("task-illegal", OWNER_A) is False
    with pytest.raises(IllegalTransitionError):
        manager.transition("task-illegal", OWNER_A, LifecycleState.PAUSED)
    with pytest.raises(IllegalTransitionError):
        manager.check_boundary("task-illegal", OWNER_A)
    with pytest.raises(IllegalTransitionError):
        manager.complete("task-illegal", OWNER_A)

    manager.start("task-illegal", OWNER_A)
    with pytest.raises(IllegalTransitionError):
        manager.start("task-illegal", OWNER_A)
    assert manager.acknowledge_pause("task-illegal", OWNER_A) is False
    assert manager.acknowledge_resume("task-illegal", OWNER_A) is False
    with pytest.raises(IllegalTransitionError):
        manager.transition("task-illegal", OWNER_A, LifecycleState.PAUSED)
    with pytest.raises(ValueError):
        manager.transition("task-illegal", OWNER_A, "not-a-state")
    with pytest.raises(IllegalTransitionError):
        manager.finalize("task-illegal", OWNER_A, LifecycleState.RUNNING)

    assert manager.request_pause("task-illegal", OWNER_A) is True
    assert manager.acknowledge_pause("task-illegal", OWNER_A) is True
    with pytest.raises(IllegalTransitionError):
        manager.complete("task-illegal", OWNER_A)

    done_manager = TaskLifecycleManager()
    done_manager.register_running("task-done", OWNER_A, goal="done")
    done = done_manager.complete("task-done", OWNER_A)
    assert done is not None and done.state is LifecycleState.COMPLETED
    with pytest.raises(IllegalTransitionError):
        done_manager.start("task-done", OWNER_A)
    with pytest.raises(IllegalTransitionError):
        done_manager.transition("task-done", OWNER_A, LifecycleState.CANCELLING)
    with pytest.raises(IllegalTransitionError):
        done_manager.complete("task-done", OWNER_A)
    with pytest.raises(IllegalTransitionError):
        done_manager.check_boundary("task-done", OWNER_A)
    assert done_manager.request_pause("task-done", OWNER_A) is False
    assert done_manager.request_resume("task-done", OWNER_A) is False
    assert done_manager.acknowledge_cancel("task-done", OWNER_A) is False
    with pytest.raises(task_control.DuplicateTaskError):
        done_manager.enqueue("task-done", OWNER_A)


def test_owner_isolation_is_fail_closed() -> None:
    manager = TaskLifecycleManager(capacity_check=lambda: False)
    manager.enqueue(
        "task-owned",
        OWNER_A,
        task_id="tid-owned",
        goal="private goal",
        checkpoint="/work/private.json",
        progress=["private step"],
        artifacts=[VERIFIED],
    )
    manager.start("task-owned", OWNER_A)

    assert manager.snapshot("task-owned", OWNER_B) is None
    assert manager.snapshot("missing", OWNER_A) is None
    assert manager.snapshot_all(OWNER_B) == ()
    assert manager.snapshot_all("") == ()
    assert [snap.slug for snap in manager.snapshot_all(OWNER_A)] == ["task-owned"]
    assert manager.request_pause("task-owned", OWNER_B) is False
    assert manager.request_resume("task-owned", OWNER_B) is False
    assert manager.request_cancel("task-owned", OWNER_B) is False
    assert manager.acknowledge_pause("task-owned", OWNER_B) is False
    assert manager.acknowledge_resume("task-owned", OWNER_B) is False
    assert manager.acknowledge_cancel("task-owned", OWNER_B) is False
    assert manager.record_progress("task-owned", OWNER_B, "injected") is False
    assert manager.record_checkpoint("task-owned", OWNER_B, "/work/bad.json") is False
    assert manager.record_artifacts("task-owned", OWNER_B, [UNVERIFIED]) is False
    assert manager.finalize("task-owned", OWNER_B, LifecycleState.COMPLETED) is None
    assert manager.complete("task-owned", OWNER_B) is None
    assert manager.fail("task-owned", OWNER_B, "hijack") is None
    assert manager.discard("task-owned", OWNER_B) is False
    with pytest.raises(task_control.TaskNotFoundError):
        manager.decision("task-owned", OWNER_B)
    with pytest.raises(task_control.TaskNotFoundError):
        manager.check_boundary("task-owned", OWNER_B)
    with pytest.raises(task_control.TaskNotFoundError):
        manager.transition("task-owned", OWNER_B, LifecycleState.PAUSING)
    with pytest.raises(task_control.TaskNotFoundError):
        manager.start("task-owned", OWNER_B)
    with pytest.raises(task_control.TaskNotFoundError):
        manager.pause_for_capacity("task-owned", OWNER_B)
    with pytest.raises(task_control.DuplicateTaskError):
        manager.enqueue("task-owned", OWNER_B)

    still = manager.snapshot("task-owned", OWNER_A)
    assert still is not None
    assert still.state is LifecycleState.RUNNING
    assert still.goal == "private goal"
    assert still.progress == ("private step",)
    assert still.checkpoint == "/work/private.json"
    assert still.artifacts == (VERIFIED,)
    assert still.pause_requested is False
    assert still.cancel_requested is False
    assert still.finished_at is None


def test_restore_from_durable_snapshot_and_record_metadata() -> None:
    durable = task_records.TaskSnapshot(
        task_id="task-restored",
        chat_id=OWNER_A,
        goal="Continue a source-backed report.",
        status="running",
        progress=("collected sources", "drafted outline"),
        partial=False,
        artifacts=(VERIFIED, UNVERIFIED),
        error=None,
        cancel_requested=False,
    )
    manager = TaskLifecycleManager()
    restored = manager.restore(
        durable,
        owner_id=OWNER_A,
        checkpoint="/work/restore.json",
        state=LifecycleState.PAUSED,
    )
    assert restored.state is LifecycleState.PAUSED
    assert restored.pause_requested is True
    assert restored.goal == durable.goal
    assert restored.progress == durable.progress
    assert restored.artifacts == durable.artifacts
    assert restored.checkpoint == "/work/restore.json"
    assert "Continue a source-backed report." in restored.resume_prompt
    assert "/work/restore.json" in restored.resume_prompt

    assert manager.request_resume("task-restored", OWNER_A) is True
    resuming = manager.snapshot("task-restored", OWNER_A)
    assert resuming is not None
    assert resuming.state is LifecycleState.RESUMING
    prompt = resuming.resume_prompt
    assert "1. collected sources" in prompt
    assert "2. drafted outline" in prompt
    assert "/work/report.md" in prompt
    assert "/work/scratch.html" not in prompt
    assert "/work/restore.json" in prompt

    metadata = record_metadata(resuming)
    assert metadata["schema"] == task_records.TASK_SCHEMA
    assert metadata["task_id"] == "task-restored"
    assert metadata["status"] == "running"
    assert metadata["lifecycle_state"] == "resuming"
    assert metadata["checkpoint"] == "/work/restore.json"
    assert metadata["artifacts"] == [dict(VERIFIED), dict(UNVERIFIED)]
    assert metadata["cancel_requested"] is False

    task_snapshot = resuming.to_task_snapshot()
    assert task_snapshot.task_id == "task-restored"
    assert task_snapshot.status == "running"
    assert task_snapshot.progress == durable.progress
    assert task_snapshot.artifacts == durable.artifacts
    assert durable_status(LifecycleState.COMPLETED) == "succeeded"
    assert durable_status(LifecycleState.FAILED) == "failed"
    assert durable_status(LifecycleState.CANCELLED) == "cancelled"
    assert durable_status(LifecycleState.WAITING_CAPACITY) == "running"
    assert durable_status("queued") == "queued"

    queued_snapshot = task_records.TaskSnapshot(
        task_id="task-queued-restore",
        chat_id=OWNER_A,
        goal="queued restore",
        status="queued",
        progress=(),
        partial=False,
        artifacts=(),
        error=None,
        cancel_requested=False,
    )
    queued = manager.restore(queued_snapshot, owner_id=OWNER_A)
    assert queued.state is LifecycleState.QUEUED
    assert manager.start("task-queued-restore", OWNER_A).state is LifecycleState.RUNNING

    cancelled_snapshot = task_records.TaskSnapshot(
        task_id="task-cancelled-restore",
        chat_id=OWNER_A,
        goal="cancel restore",
        status="running",
        progress=(),
        partial=False,
        artifacts=(),
        error=None,
        cancel_requested=True,
    )
    cancelled = manager.restore(cancelled_snapshot, owner_id=OWNER_A)
    assert cancelled.state is LifecycleState.CANCELLING
    assert manager.request_resume("task-cancelled-restore", OWNER_A) is False
    assert manager.acknowledge_cancel("task-cancelled-restore", OWNER_A) is True
    assert (
        manager.snapshot("task-cancelled-restore", OWNER_A).state  # type: ignore[union-attr]
        is LifecycleState.CANCELLED
    )

    terminal_snapshot = task_records.TaskSnapshot(
        task_id="task-terminal-restore",
        chat_id=OWNER_A,
        goal="already done",
        status="failed",
        progress=(),
        partial=False,
        artifacts=(),
        error="failed earlier",
        cancel_requested=False,
    )
    with pytest.raises(ValueError):
        manager.restore(terminal_snapshot, owner_id=OWNER_A)
