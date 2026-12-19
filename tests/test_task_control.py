"""Phase 7A task runtime control tests (in-process, no DB or network)."""

from __future__ import annotations

import asyncio
import threading

import pytest

from apps.task_control import (
    DEFAULT_MAX_CONCURRENT,
    ActiveTaskRegistry,
    ConcurrencyLimitError,
    ControlDecision,
    DuplicateTaskError,
    TaskNotFoundError,
    check_control,
)

OWNER_A = "owner-a"
OWNER_B = "owner-b"


def test_registry_lifecycle_and_snapshot() -> None:
    registry = ActiveTaskRegistry()
    handle = object()

    snap = registry.register(
        " task-1 ",
        OWNER_A,
        handle=handle,
        task_id="task-id-1",
        goal="write a report",
        checkpoint="/tmp/checkpoint.json",
        artifacts=[{"path": "/tmp/a.pdf", "sha256": "a" * 64, "verified": True}],
    )

    assert snap.slug == "task-1"
    assert snap.owner_id == OWNER_A
    assert snap.task_id == "task-id-1"
    assert snap.status == "running"
    assert snap.pause_requested is False
    assert snap.cancel_requested is False
    assert snap.goal == "write a report"
    assert snap.checkpoint == "/tmp/checkpoint.json"
    assert snap.artifacts[0]["verified"] is True
    assert registry.active_count == 1
    assert registry.available_slots == DEFAULT_MAX_CONCURRENT - 1
    assert registry.get_handle("task-1", OWNER_A) is handle

    assert registry.record_progress("task-1", OWNER_A, "step 1") is True
    assert registry.record_progress("task-1", OWNER_A, "step 2") is True
    assert registry.record_checkpoint("task-1", OWNER_A, "/tmp/cp2.json") is True
    assert (
        registry.record_artifacts(
            "task-1",
            OWNER_A,
            [
                {"path": "/tmp/a.pdf", "sha256": "b" * 64, "verified": True},
                {"path": "/tmp/b.md", "sha256": "c" * 64, "verified": True},
            ],
        )
        is True
    )
    updated = registry.snapshot("task-1", OWNER_A)
    assert updated is not None
    assert updated.progress == ("step 1", "step 2")
    assert updated.checkpoint == "/tmp/cp2.json"
    assert [item["path"] for item in updated.artifacts] == ["/tmp/a.pdf", "/tmp/b.md"]
    assert updated.artifacts[0]["sha256"] == "b" * 64

    replacement = object()
    assert registry.set_handle("task-1", OWNER_A, replacement) is True
    assert registry.get_handle("task-1", OWNER_A) is replacement

    final = registry.unregister("task-1", OWNER_A)
    assert final is not None
    assert final.status == "completed"
    assert final.progress == ("step 1", "step 2")
    assert len(final.artifacts) == 2
    assert registry.active_count == 0
    assert registry.snapshot("task-1", OWNER_A) is None
    assert registry.get_handle("task-1", OWNER_A) is None
    # Slug can be reused after unregistering.
    assert registry.register("task-1", OWNER_B).owner_id == OWNER_B


def test_register_validation() -> None:
    with pytest.raises(ValueError):
        ActiveTaskRegistry(max_concurrent=0)
    with pytest.raises(ValueError):
        ActiveTaskRegistry(max_concurrent=-1)
    with pytest.raises(ValueError):
        ActiveTaskRegistry(max_concurrent=True)
    registry = ActiveTaskRegistry()
    with pytest.raises(ValueError):
        registry.register("", OWNER_A)
    with pytest.raises(ValueError):
        registry.register("task-1", "  ")


def test_bounded_concurrency_default_and_configurable() -> None:
    registry = ActiveTaskRegistry()
    assert registry.max_concurrent == DEFAULT_MAX_CONCURRENT == 2
    registry.register("a", OWNER_A)
    registry.register("b", OWNER_B)
    with pytest.raises(ConcurrencyLimitError):
        registry.register("c", OWNER_A)
    assert registry.active_count == 2
    assert registry.available_slots == 0
    assert registry.snapshot("c", OWNER_A) is None

    assert registry.unregister("a", OWNER_A) is not None
    assert registry.available_slots == 1
    registry.register("c", OWNER_A)
    assert registry.active_count == 2

    wider = ActiveTaskRegistry(max_concurrent=3)
    for slug in ("a", "b", "c"):
        wider.register(slug, OWNER_A)
    with pytest.raises(ConcurrencyLimitError):
        wider.register("d", OWNER_A)

    narrower = ActiveTaskRegistry(max_concurrent=1)
    narrower.register("only", OWNER_A)
    with pytest.raises(ConcurrencyLimitError):
        narrower.register("second", OWNER_A)


def test_thread_safe_bounded_registration() -> None:
    registry = ActiveTaskRegistry(max_concurrent=2)
    barrier = threading.Barrier(8)
    successes: list[str] = []
    rejected: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            registry.register(f"task-{idx}", OWNER_A)
        except ConcurrencyLimitError:
            with lock:
                rejected.append(f"task-{idx}")
        else:
            with lock:
                successes.append(f"task-{idx}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(successes) == 2
    assert len(rejected) == 6
    assert registry.active_count == 2


def test_pause_resume_decision_flow() -> None:
    registry = ActiveTaskRegistry()
    registry.register("task-1", OWNER_A, goal="long task")

    assert check_control(registry, "task-1", OWNER_A) is ControlDecision.CONTINUE
    assert registry.request_pause("task-1", OWNER_A) is True
    assert check_control(registry, "task-1", OWNER_A) is ControlDecision.PAUSE
    snap = registry.snapshot("task-1", OWNER_A)
    assert snap is not None
    assert snap.status == "pausing"
    assert snap.pause_requested is True
    # Pause request is idempotent.
    assert registry.request_pause("task-1", OWNER_A) is True

    assert registry.acknowledge_pause("task-1", OWNER_A) is True
    paused = registry.snapshot("task-1", OWNER_A)
    assert paused is not None
    assert paused.status == "paused"
    assert paused.pause_requested is False
    assert registry.decision("task-1", OWNER_A) is ControlDecision.PAUSE
    # Acknowledging again is a no-op.
    assert registry.acknowledge_pause("task-1", OWNER_A) is True
    # A paused task must not unregister as a completed success.
    final_paused = registry.unregister("task-1", OWNER_A)
    assert final_paused is not None
    assert final_paused.status == "paused"

    registry.register("task-2", OWNER_A)
    assert registry.request_resume("task-2", OWNER_A) is False
    assert registry.request_pause("task-2", OWNER_A) is True
    assert registry.request_resume("task-2", OWNER_A) is True
    resumed = registry.snapshot("task-2", OWNER_A)
    assert resumed is not None
    assert resumed.status == "running"
    assert resumed.pause_requested is False
    assert registry.decision("task-2", OWNER_A) is ControlDecision.CONTINUE

    assert registry.request_pause("task-2", OWNER_A) is True
    assert registry.acknowledge_pause("task-2", OWNER_A) is True
    assert registry.request_resume("task-2", OWNER_A) is True
    assert registry.snapshot("task-2", OWNER_A).status == "running"  # type: ignore[union-attr]
    assert registry.acknowledge_pause("task-2", OWNER_A) is False


def test_cancel_overrides_pause_and_preserves_artifacts() -> None:
    registry = ActiveTaskRegistry()
    registry.register(
        "task-c",
        OWNER_A,
        goal="publish report",
        checkpoint="/tmp/cp.json",
        artifacts=[{"path": "/tmp/verified.pdf", "sha256": "d" * 64, "verified": True}],
    )
    assert registry.record_progress("task-c", OWNER_A, "halfway") is True
    assert registry.request_pause("task-c", OWNER_A) is True
    assert registry.request_cancel("task-c", OWNER_A) is True
    assert registry.decision("task-c", OWNER_A) is ControlDecision.CANCEL

    snap = registry.snapshot("task-c", OWNER_A)
    assert snap is not None
    assert snap.cancel_requested is True
    assert snap.pause_requested is False
    assert snap.status == "cancelling"
    assert snap.checkpoint == "/tmp/cp.json"
    assert snap.artifacts[0]["verified"] is True

    # Cancel is sticky: pause/resume/acknowledge cannot undo it.
    assert registry.request_pause("task-c", OWNER_A) is False
    assert registry.request_resume("task-c", OWNER_A) is False
    assert registry.acknowledge_pause("task-c", OWNER_A) is False
    assert registry.request_cancel("task-c", OWNER_A) is True
    assert registry.decision("task-c", OWNER_A) is ControlDecision.CANCEL

    final = registry.unregister("task-c", OWNER_A)
    assert final is not None
    assert final.status == "cancelled"
    assert final.progress == ("halfway",)
    assert final.checkpoint == "/tmp/cp.json"
    assert final.artifacts == (
        {"path": "/tmp/verified.pdf", "sha256": "d" * 64, "verified": True},
    )
    assert registry.active_count == 0


def test_unregister_explicit_status_and_unknown_task() -> None:
    registry = ActiveTaskRegistry()
    registry.register("task-1", OWNER_A)
    with pytest.raises(ValueError):
        registry.unregister("task-1", OWNER_A, final_status="succeeded")
    assert registry.active_count == 1
    failed = registry.unregister("task-1", OWNER_A, final_status="failed")
    assert failed is not None and failed.status == "failed"

    assert registry.unregister("missing", OWNER_A) is None
    assert registry.request_pause("missing", OWNER_A) is False
    assert registry.request_resume("missing", OWNER_A) is False
    assert registry.request_cancel("missing", OWNER_A) is False
    assert registry.record_progress("missing", OWNER_A, "x") is False
    assert registry.record_checkpoint("missing", OWNER_A, "/tmp/x") is False
    assert registry.record_artifacts("missing", OWNER_A, []) is False
    with pytest.raises(TaskNotFoundError):
        check_control(registry, "missing", OWNER_A)


def test_duplicate_registration_rejected() -> None:
    registry = ActiveTaskRegistry()
    handle = object()
    original = registry.register("dup", OWNER_A, handle=handle, goal="first")
    with pytest.raises(DuplicateTaskError):
        registry.register("dup", OWNER_A, goal="second")
    with pytest.raises(DuplicateTaskError):
        registry.register("dup", OWNER_B, goal="hijack")

    snap = registry.snapshot("dup", OWNER_A)
    assert snap is not None
    assert snap.goal == "first"
    assert snap.owner_id == original.owner_id
    assert registry.get_handle("dup", OWNER_A) is handle
    assert registry.active_count == 1

    registry.unregister("dup", OWNER_A)
    assert registry.register("dup", OWNER_B, goal="new owner").owner_id == OWNER_B


def test_owner_isolation() -> None:
    registry = ActiveTaskRegistry()
    registry.register(
        "owned-by-a",
        OWNER_A,
        handle="handle-a",
        checkpoint="/tmp/a.json",
        artifacts=[{"path": "/tmp/a.pdf", "verified": True}],
    )
    registry.register("owned-by-b", OWNER_B, handle="handle-b")

    assert registry.snapshot("owned-by-a", OWNER_B) is None
    assert registry.get_handle("owned-by-a", OWNER_B) is None
    assert registry.set_handle("owned-by-a", OWNER_B, "stolen") is False
    assert registry.request_pause("owned-by-a", OWNER_B) is False
    assert registry.request_resume("owned-by-a", OWNER_B) is False
    assert registry.request_cancel("owned-by-a", OWNER_B) is False
    assert registry.acknowledge_pause("owned-by-a", OWNER_B) is False
    assert registry.record_progress("owned-by-a", OWNER_B, "injected") is False
    assert registry.record_checkpoint("owned-by-a", OWNER_B, "/tmp/bad") is False
    assert registry.record_artifacts("owned-by-a", OWNER_B, []) is False
    assert registry.unregister("owned-by-a", OWNER_B) is None
    with pytest.raises(TaskNotFoundError):
        check_control(registry, "owned-by-a", OWNER_B)

    # The wrong-owner calls changed nothing.
    still_a = registry.snapshot("owned-by-a", OWNER_A)
    assert still_a is not None
    assert still_a.status == "running"
    assert still_a.cancel_requested is False
    assert still_a.pause_requested is False
    assert still_a.progress == ()
    assert still_a.checkpoint == "/tmp/a.json"
    assert still_a.artifacts == ({"path": "/tmp/a.pdf", "verified": True},)
    assert registry.get_handle("owned-by-a", OWNER_A) == "handle-a"

    assert [s.slug for s in registry.snapshot_all(OWNER_A)] == ["owned-by-a"]
    assert [s.slug for s in registry.snapshot_all(OWNER_B)] == ["owned-by-b"]
    assert registry.snapshot_all("") == ()


async def test_registry_usable_from_event_loop() -> None:
    registry = ActiveTaskRegistry(max_concurrent=2)

    def register_and_pause(slug: str) -> ControlDecision:
        registry.register(slug, OWNER_A)
        registry.request_pause(slug, OWNER_A)
        return check_control(registry, slug, OWNER_A)

    decisions = await asyncio.gather(
        asyncio.to_thread(register_and_pause, "async-1"),
        asyncio.to_thread(register_and_pause, "async-2"),
    )
    assert decisions == [ControlDecision.PAUSE, ControlDecision.PAUSE]
    assert registry.active_count == 2
    with pytest.raises(ConcurrencyLimitError):
        registry.register("async-3", OWNER_A)
