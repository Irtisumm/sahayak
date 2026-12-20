"""Context-exhaustion classification and bounded auto-continuation (2026-12-20).

Accepted-run evidence: task-47c1dd8ddc8f0d8b produced every validated
deliverable and still closed as ``failed`` because the worker session hit its
context window at the very end; task-842d176cd93a1fdf delivered the same way.
These tests pin the honest classification (validated deliverables + context
reset => success with a note, never a silent failure) and the one-shot
auto-continuation for genuinely partial results.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from apps import agent_tasks, task_records
from tests.test_agent_tasks import (  # noqa: F401
    FakeProcess,
    SpyingQueue,
    _configure,
    _outbox_payloads,
    _write_manifest,
)

_RESEARCH_PROMPT = "১৫টি জার্মান বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট তৈরি করো"


def _manifest_with_validation(
    results_dir: Path,
    slug: str,
    artifacts: list[Path],
    *,
    ok: bool,
    checks: list[tuple[str, bool]],
    error: str = "hermes exited 1 (result frame 1)",
    final_text: str = (
        "This conversation (including attachments) has grown too large to send "
        "to sahayak-qwen37-flash, and Hermes couldn't shrink it enough "
        "automatically. Session auto-reset."
    ),
) -> Path:
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    manifest = task_dir / "manifest.json"
    payload: dict[str, Any] = {
        "ok": ok,
        "summary": "ডেলিভারেবল তৈরি হয়েছে।",
        "artifacts": [
            {
                "path": str(path.resolve()),
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in artifacts
        ],
        "spend": {"requests": 3},
        "status": "succeeded" if ok else "failed",
        "error": error,
        "hermes": {"exit_code": 1, "final_text": final_text},
        "validation": {
            "ok": all(ok for _name, ok in checks),
            "checks": [{"name": name, "ok": ok, "detail": ""} for name, ok in checks]
            + [{"name": "validation:all", "ok": all(ok for _n, ok in checks), "detail": ""}],
        },
    }
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    return manifest


def _partial_validation_manifest(
    results_dir: Path,
    slug: str,
    artifacts: list[Path],
) -> Path:
    return _manifest_with_validation(
        results_dir,
        slug,
        artifacts,
        ok=False,
        checks=[
            ("custom:artifacts", True),
            ("custom:requested_pdf", False),
            ("custom:requested_xlsx", True),
        ],
    )


def _patch_runner(monkeypatch: pytest.MonkeyPatch, returncode: int = 1) -> None:
    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=returncode)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)


async def test_validated_deliverables_with_context_reset_are_succeeded(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = agent_tasks._task_slug("12345", _RESEARCH_PROMPT)
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4 fake")
    xlsx = tmp_path / "university_comparison.xlsx"
    xlsx.write_bytes(b"PK\x03\x04 fake")
    roadmap = tmp_path / "application_roadmap.md"
    roadmap.write_text("# Roadmap\n", encoding="utf-8")
    _manifest_with_validation(
        results_dir,
        slug,
        [report, xlsx, roadmap],
        ok=False,
        checks=[
            ("custom:artifacts", True),
            ("custom:requested_pdf", True),
            ("custom:requested_xlsx", True),
            ("custom:report.pdf:pdf:eof", True),
            ("custom:university_comparison.xlsx:xlsx", True),
        ],
    )
    _patch_runner(monkeypatch)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, "12345", _RESEARCH_PROMPT)

    snapshot = await task_records.snapshot(fake_deps, slug, "12345")
    assert snapshot is not None and snapshot.status == "succeeded"
    payloads = await _outbox_payloads(fake_deps)
    assert "কনটেক্সট সীমা" in payloads[1]["text"]


async def test_partial_with_context_reset_schedules_one_continuation(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = agent_tasks._task_slug("12345", _RESEARCH_PROMPT)
    report = tmp_path / "partial_research.md"
    report.write_text("# Verified partial research\n", encoding="utf-8")
    _partial_validation_manifest(results_dir, slug, [report])
    _patch_runner(monkeypatch)
    fake_deps.queue = SpyingQueue()

    def fake_stage(results_dir: Path, new_slug: str, snapshot: Any) -> tuple[Any, Any, Any]:
        seed = tmp_path / "autocontinue-seed"
        return seed, [], None

    monkeypatch.setattr(agent_tasks, "_stage_resume_seed", fake_stage)
    scheduled: list[str] = []

    async def fake_resume(*args: Any, **kwargs: Any) -> None:
        scheduled.append(str(kwargs.get("new_slug") or ""))

    monkeypatch.setattr(agent_tasks, "run_resumed_agent_task", fake_resume)
    await agent_tasks.run_agent_task(fake_deps, "12345", _RESEARCH_PROMPT)

    assert scheduled, "auto-continuation background run was scheduled"
    source = await task_records.snapshot(fake_deps, slug, "12345")
    assert source is not None and source.status == "failed"
    async with fake_deps.session_factory() as session:
        from core.db.models import Task

        row = await session.get(Task, slug)
        assert row is not None
        result = row.result or {}
        assert isinstance(result.get("autocontinue"), dict)


async def test_autocontinue_runs_at_most_once_per_source(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = agent_tasks._task_slug("12345", _RESEARCH_PROMPT)
    report = tmp_path / "partial_research.md"
    report.write_text("# Verified partial research\n", encoding="utf-8")
    _partial_validation_manifest(results_dir, slug, [report])
    _patch_runner(monkeypatch)
    fake_deps.queue = SpyingQueue()

    def fake_stage(results_dir: Path, new_slug: str, snapshot: Any) -> tuple[Any, Any, Any]:
        return tmp_path / "autocontinue-seed", [], None

    monkeypatch.setattr(agent_tasks, "_stage_resume_seed", fake_stage)
    await task_records.create_or_touch(fake_deps, slug, "12345", _RESEARCH_PROMPT)
    first = await task_records.autocontinue_started(fake_deps, slug, "task-continuation-1")
    assert first is True
    second = await task_records.autocontinue_started(fake_deps, slug, "task-continuation-2")
    assert second is False


async def test_autocontinue_kill_switch_disables_continuation(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("SAHAYAK_TASK_AUTOCONTINUE", "0")
    slug = agent_tasks._task_slug("12345", _RESEARCH_PROMPT)
    report = tmp_path / "partial_research.md"
    report.write_text("# Partial\n", encoding="utf-8")
    _manifest_with_validation(
        results_dir,
        slug,
        [report],
        ok=False,
        checks=[
            ("custom:artifacts", True),
            ("custom:requested_pdf", False),
        ],
    )
    _patch_runner(monkeypatch)
    fake_deps.queue = SpyingQueue()

    def fail_stage(*args: Any, **kwargs: Any) -> tuple[Any, Any, Any]:
        raise AssertionError("auto-continuation must not run when disabled")

    monkeypatch.setattr(agent_tasks, "_stage_resume_seed", fail_stage)
    await agent_tasks.run_agent_task(fake_deps, "12345", _RESEARCH_PROMPT)

    snapshot = await task_records.snapshot(fake_deps, slug, "12345")
    assert snapshot is not None and snapshot.status == "failed"
    async with fake_deps.session_factory() as session:
        from core.db.models import Task

        row = await session.get(Task, slug)
        assert row is not None
        assert not (row.result or {}).get("autocontinue")
