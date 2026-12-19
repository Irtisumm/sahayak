"""Phase 7A task recovery tests (in-memory SQLite, no network, no production)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from apps import task_records, task_recovery
from apps.task_records import TaskSnapshot
from core.db.models import Task


async def _age_task(deps, task_id: str, seconds: int) -> None:
    async with deps.session_factory() as session:
        row = await session.get(Task, task_id)
        assert row is not None
        row.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds)
        await session.commit()


async def test_find_interrupted_is_owner_scoped_and_stale_only(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-stale", "12345", "research report")
    await task_records.append_progress(fake_deps, "task-stale", "collected two sources")
    await _age_task(fake_deps, "task-stale", 600)

    await task_records.create_or_touch(fake_deps, "task-fresh", "12345", "fresh task")
    await task_records.create_or_touch(fake_deps, "task-done", "12345", "done task")
    await task_records.mark_succeeded(fake_deps, "task-done", "done")
    await _age_task(fake_deps, "task-done", 600)
    await task_records.create_or_touch(fake_deps, "task-other", "99999", "other owner")
    await _age_task(fake_deps, "task-other", 600)

    found = await task_recovery.find_interrupted(fake_deps, older_than_seconds=120)
    assert [snap.task_id for snap in found] == ["task-stale"]
    snap = found[0]
    assert snap.goal == "research report"
    assert snap.progress == ("collected two sources",)
    assert snap.status == "running"
    assert snap.chat_id == "12345"


async def test_build_resume_prompt_includes_goal_progress_and_verified_only() -> None:
    snapshot = TaskSnapshot(
        task_id="t1",
        chat_id="12345",
        goal="Prepare a source-backed report on solar policy.",
        status="running",
        progress=("collected two sources", "drafted outline"),
        partial=False,
        artifacts=(
            {"path": "/work/report.md", "size": 120, "sha256": "a" * 64, "verified": True},
            {"path": "/work/scratch.html", "size": 50, "sha256": "b" * 64, "verified": False},
        ),
        error=None,
        cancel_requested=False,
    )
    prompt = task_recovery.build_resume_prompt(snapshot)
    assert "Prepare a source-backed report on solar policy." in prompt
    assert "1. collected two sources" in prompt
    assert "2. drafted outline" in prompt
    assert "/work/report.md" in prompt
    assert "/work/scratch.html" not in prompt
    assert "do not repeat" in prompt.casefold()


def test_resume_prompt_can_describe_the_seeded_workspace() -> None:
    snapshot = TaskSnapshot(
        task_id="t1",
        chat_id="12345",
        goal="Finish the report.",
        status="failed",
        progress=("draft written",),
        partial=True,
        artifacts=(),
        error="interrupted",
        cancel_requested=False,
        checkpoint="/host/checkpoint.json",
    )
    prompt = task_recovery.build_resume_prompt(
        snapshot,
        artifacts=[
            {
                "path": "/workspace/draft.md",
                "size": 10,
                "sha256": "d" * 64,
                "verified": True,
            }
        ],
        checkpoint_path="/workspace/checkpoint-checkpoint.json",
    )
    assert "/workspace/draft.md" in prompt
    assert "/host/checkpoint.json" not in prompt
    assert "Resume checkpoint: /workspace/checkpoint-checkpoint.json" in prompt


def test_decide_recovery_actions() -> None:
    base: dict[str, Any] = dict(
        task_id="t1",
        chat_id="12345",
        goal="goal",
        status="running",
        progress=(),
        partial=False,
        artifacts=(),
        error=None,
        cancel_requested=False,
    )
    assert task_recovery.decide_recovery(TaskSnapshot(**base)).action == "retry"
    resumed = TaskSnapshot(**{**base, "progress": ("step one",)})
    assert task_recovery.decide_recovery(resumed).action == "resume"
    cancelled = TaskSnapshot(**{**base, "cancel_requested": True})
    assert task_recovery.decide_recovery(cancelled).action == "fail"
    with pytest.raises(ValueError):
        task_recovery.RecoveryDecision("unknown", "reason")


async def test_mark_interrupted_is_honest_and_owner_scoped(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-run", "12345", "long task")
    await task_records.append_progress(fake_deps, "task-run", "partial work")
    await task_records.mark_partial(
        fake_deps,
        "task-run",
        [{"path": "/work/partial.md", "size": 10, "sha256": "c" * 64}],
        "runner exited early",
    )
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-run")
        assert row is not None
        row.status = "running"
        row.finished_at = None
        await session.commit()

    assert await task_recovery.mark_interrupted(fake_deps, "task-run") is True
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-run")
        assert row is not None
        assert row.status == "failed"
        assert row.finished_at is not None
        assert row.error["code"] == "interrupted"
        assert "interrupted" in row.error["detail"]
        assert row.result["partial"] is True
        assert row.result["interrupted"] is True

    # Terminal and other-owner records are never touched.
    assert await task_recovery.mark_interrupted(fake_deps, "task-run") is False
    await task_records.create_or_touch(fake_deps, "task-foreign", "99999", "not mine")
    assert await task_recovery.mark_interrupted(fake_deps, "task-foreign") is False
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-foreign")
        assert row is not None
        assert row.status == "running"
