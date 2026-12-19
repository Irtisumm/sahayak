"""Durable Phase 7A task-record tests (existing tasks table, no migration)."""

from __future__ import annotations

from pathlib import Path

from apps import task_records
from core.db.models import Task


async def test_task_record_lifecycle_and_owner_scope(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-abc", "12345", "research a topic")
    await task_records.append_progress(fake_deps, "task-abc", "started")
    await task_records.append_progress(fake_deps, "task-abc", "45 seconds")
    await task_records.mark_succeeded(
        fake_deps,
        "task-abc",
        "done",
        [{"path": "/tmp/report.pdf", "size": 12, "sha256": "a" * 64}],
    )

    snap = await task_records.snapshot(fake_deps, "task-abc", "12345")
    assert snap is not None
    assert snap.status == "succeeded"
    assert snap.partial is False
    assert snap.progress == ("started", "45 seconds")
    assert Path(snap.artifacts[0]["path"]).name == "report.pdf"
    assert await task_records.snapshot(fake_deps, "task-abc", "99999") is None

    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-abc")
        assert row is not None
        assert row.reply_chat_id == "12345"
        assert row.plan["schema"] == task_records.TASK_SCHEMA
        assert row.plan["progress"][1]["sequence"] == 2


async def test_partial_and_cancel_are_explicit(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-partial", "12345", "research")
    await task_records.mark_partial(
        fake_deps,
        "task-partial",
        [{"path": "/tmp/partial.md", "size": 10, "sha256": "b" * 64}],
        "worker exited before completion",
    )
    snap = await task_records.snapshot(fake_deps, "task-partial", "12345")
    assert snap is not None
    assert snap.status == "failed"
    assert snap.partial is True
    assert Path(snap.artifacts[0]["path"]).name == "partial.md"

    assert await task_records.request_cancel(fake_deps, "task-partial", "99999") is False
    assert await task_records.request_cancel(fake_deps, "task-partial", "12345") is False
    await task_records.create_or_touch(fake_deps, "task-cancel", "12345", "cancel me")
    assert await task_records.request_cancel(fake_deps, "task-cancel", "12345") is True
    snap = await task_records.snapshot(fake_deps, "task-cancel", "12345")
    assert snap is not None
    assert snap.cancel_requested is True


async def test_checkpoint_records_hash_without_copying(fake_deps, tmp_path: Path) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text('{"ok": true}\n', encoding="utf-8")
    await task_records.create_or_touch(fake_deps, "task-cp", "12345", "long task")
    await task_records.set_checkpoint(fake_deps, "task-cp", checkpoint)
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-cp")
    assert row is not None
    assert row.plan["checkpoint"]["path"] == str(checkpoint.resolve())
    assert len(row.plan["checkpoint"]["sha256"]) == 64


async def test_pause_state_is_durable(fake_deps) -> None:
    await task_records.create_or_touch(fake_deps, "task-pause", "12345", "pause me")
    assert await task_records.set_pause_state(
        fake_deps, "task-pause", paused=True
    ) is True
    snap = await task_records.snapshot(fake_deps, "task-pause", "12345")
    assert snap is not None and snap.paused is True
    assert await task_records.set_pause_state(
        fake_deps, "task-pause", paused=False
    ) is True
    snap = await task_records.snapshot(fake_deps, "task-pause", "12345")
    assert snap is not None and snap.paused is False


async def test_seed_resumed_state_keeps_provenance_and_verified_files(
    fake_deps, tmp_path: Path
) -> None:
    source = task_records.TaskSnapshot(
        task_id="task-old",
        chat_id="12345",
        goal="finish the report",
        status="failed",
        progress=("fetched sources", "wrote draft"),
        partial=True,
        artifacts=(
            {
                "path": str(tmp_path / "draft.md"),
                "size": 4,
                "sha256": "c" * 64,
                "verified": True,
            },
        ),
        error="interrupted",
        cancel_requested=False,
        checkpoint=str(tmp_path / "checkpoint.json"),
    )
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text("{}\n", encoding="utf-8")
    await task_records.create_or_touch(fake_deps, "task-new", "12345", "resume")
    assert await task_records.seed_resumed_state(
        fake_deps,
        "task-new",
        source,
        artifacts=[
            {
                "path": "/workspace/draft.md",
                "size": 4,
                "sha256": "c" * 64,
                "verified": True,
            }
        ],
        checkpoint=checkpoint,
    )
    snap = await task_records.snapshot(fake_deps, "task-new", "12345")
    assert snap is not None
    assert snap.status == "running"
    assert snap.progress == ("fetched sources", "wrote draft")
    assert snap.paused is False
    assert snap.checkpoint == str(checkpoint.resolve())
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, "task-new")
    assert row is not None
    assert row.plan["resumed_from"] == "task-old"
    assert row.result["resumed_from"] == "task-old"
    assert row.result["artifacts"][0]["path"] == "/workspace/draft.md"
