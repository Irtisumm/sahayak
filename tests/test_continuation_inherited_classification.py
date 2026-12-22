"""Cumulative completion of resumed continuations with inherited deliverables.

Production evidence 2026-12-22 (13:15–13:34 UTC):
- attempt 1 ``task-da0c30d02c4b6581`` hit the context window after delivering
  ``amazon_wholesale_business_workbook.xlsx`` (exit 1, markers present) →
  partial delivery + automatic continuation;
- attempt 2 ``task-5fb700cedfd4dbd4`` finished cleanly (exit 0), produced the
  PDF report and 90-day action plan and reused the inherited workbook
  unchanged. Every validation check passed except
  ``custom:seed_updated:amazon_wholesale_business_workbook.xlsx`` ("deliverable
  is unchanged from the seed"), which is expected for an inherited,
  already-delivered artifact — so the continuation was misclassified as
  failed/partial and the owner was told both attempts were incomplete.

These tests pin the general correction: an inherited, already-delivered
deliverable that stays unchanged satisfies its seed_updated check, and a
clean or context-exhausted session with every other check passing is a
completed task — while genuinely missing deliverables or non-inherited
unchanged files still fail.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from apps import agent_tasks, task_records
from apps.task_records import TaskSnapshot
from tests.conftest import OWNER_ID, SpyingQueue
from tests.test_agent_tasks import (
    FakeProcess,
    _configure,
    _outbox_payloads,
)

_XLSX = "amazon_wholesale_business_workbook.xlsx"
_PDF = "amazon_wholesale_business_report.pdf"
_MD = "amazon_wholesale_90day_action_plan.md"
_SEED_CHECK = f"custom:seed_updated:{_XLSX}"


def _write(path: Path, content: bytes) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {
        "path": str(path.resolve()),
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def _manifest_payload(
    artifacts: list[dict[str, Any]],
    *,
    checks: list[tuple[str, bool]],
    exit_code: int = 0,
    error: str | None = None,
    final_text: str = "সব ফাইল তৈরি ও যাচাই করা হয়েছে।",
    summary: str = "সব ফাইল তৈরি ও যাচাই করা হয়েছে।",
) -> dict[str, Any]:
    all_ok = all(ok for _name, ok in checks)
    return {
        "ok": False,
        "status": "failed",
        "summary": summary,
        "artifacts": artifacts,
        "spend": {"delta_requests": 30},
        "error": error,
        "hermes": {
            "exit_code": exit_code,
            "error": None,
            "requests_upper": 30,
            "tokens": {"input": 845284, "output": 19173},
            "final_text": final_text,
        },
        "validation": {
            "ok": all_ok,
            "checks": [{"name": name, "ok": ok, "detail": ""} for name, ok in checks]
            + [{"name": "validation:all", "ok": all_ok, "detail": ""}],
        },
    }


def _manifest(artifacts: list[dict[str, Any]], **kwargs: Any) -> Any:
    return agent_tasks.RunnerManifest.model_validate(_manifest_payload(artifacts, **kwargs))


def _source_snapshot() -> TaskSnapshot:
    return TaskSnapshot(
        task_id="task-src-1",
        chat_id=OWNER_ID,
        goal="prepare the workbook, PDF report and 90-day plan",
        status="failed",
        progress=(),
        partial=True,
        artifacts=(
            {
                "path": "/data/agent-tasks/task-src-1/" + _XLSX,
                "size": 10,
                "sha256": "0" * 64,
                "verified": True,
            },
        ),
        error="task_failed",
        cancel_requested=False,
        continuation_depth=0,
        stages_done=("requirements",),
        stages_pending=("research", "synthesis", "artifacts"),
    )


def _incident_checks(
    *, seed_updated_ok: bool = False, pdf_ok: bool = True
) -> list[tuple[str, bool]]:
    return [
        ("custom:artifacts", True),
        ("custom:requested_pdf", pdf_ok),
        ("custom:requested_xlsx", True),
        (_SEED_CHECK, seed_updated_ok),
        (f"custom:{_PDF}:pdf:header", True),
        (f"custom:{_PDF}:pdf:eof", True),
        (f"custom:{_PDF}:pdf:page", True),
        (f"custom:{_XLSX}:xlsx", True),
        (f"custom:{_XLSX}:formulas", True),
    ]


def test_inherited_unchanged_deliverable_is_exempt_from_seed_updated() -> None:
    workbook = {"path": "C:/out/" + _XLSX, "size": 16292, "sha256": "a" * 64}
    manifest = _manifest(
        [workbook],
        checks=_incident_checks(),
        summary="done",
    )
    inherited = [
        {"path": "/workspace/" + _XLSX, "size": 16292, "sha256": "a" * 64, "verified": True}
    ]
    exemptions = agent_tasks._inherited_seed_exemptions(manifest, inherited)
    assert exemptions == frozenset({_SEED_CHECK})
    assert agent_tasks._deliverables_validated(manifest) is False
    assert agent_tasks._deliverables_validated(manifest, ignore=exemptions) is True
    assert agent_tasks._session_clean(manifest) is True


def test_non_inherited_or_changed_artifact_is_not_exempt() -> None:
    workbook = {"path": "C:/out/" + _XLSX, "size": 16292, "sha256": "a" * 64}
    manifest = _manifest([workbook], checks=_incident_checks())
    # Different sha in the inherited inventory → not an inherited file.
    other = [{"path": "/workspace/" + _XLSX, "size": 16292, "sha256": "b" * 64}]
    assert agent_tasks._inherited_seed_exemptions(manifest, other) == frozenset()
    assert agent_tasks._inherited_seed_exemptions(manifest, None) == frozenset()
    assert (
        agent_tasks._deliverables_validated(
            manifest, ignore=agent_tasks._inherited_seed_exemptions(manifest, other)
        )
        is False
    )


async def test_continuation_with_inherited_deliverable_completes(
    fake_deps: Any, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = "task-cont-1"
    inherited_workbook = _write(results_dir / slug / _XLSX, b"PK\x03\x04 inherited workbook")
    other_workbook = _write(tmp_path / "other" / _XLSX, b"PK\x03\x04 a different workbook")
    assert inherited_workbook["sha256"] != other_workbook["sha256"]
    pdf = _write(results_dir / slug / _PDF, b"%PDF-1.3 synthetic report")
    plan = _write(results_dir / slug / _MD, b"# 90 day plan\n")
    payload = _manifest_payload(
        [inherited_workbook, pdf, plan],
        checks=_incident_checks(),
        exit_code=0,
        summary="রিপোর্ট ও ৯০ দিনের পরিকল্পনা তৈরি হয়েছে।",
    )
    (results_dir / slug / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=0)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    inherited = [
        {
            "path": f"/workspace/{_XLSX}",
            "size": inherited_workbook["size"],
            "sha256": inherited_workbook["sha256"],
            "verified": True,
        }
    ]
    seed = tmp_path / "seed"
    (seed / "state").mkdir(parents=True)
    # Seeded baseline differs from the mutable "other" file to prove identity
    # is matched on sha+size, not just the name.
    (seed / _XLSX).write_bytes((results_dir / slug / _XLSX).read_bytes())

    await agent_tasks.run_resumed_agent_task(
        fake_deps,
        OWNER_ID,
        _source_snapshot(),
        new_slug=slug,
        seed_dir=seed,
        prompt="Resume the unfinished task; reuse the inherited workbook.",
        inherited_artifacts=inherited,
    )

    snapshot = await task_records.snapshot(fake_deps, slug, OWNER_ID)
    assert snapshot is not None and snapshot.status == "succeeded"
    assert [Path(item["path"]).name for item in snapshot.artifacts] == [_PDF, _MD]
    payloads = await _outbox_payloads(fake_deps)
    documents = [Path(item["path"]).name for item in payloads if item.get("type") == "document"]
    assert documents == [_PDF, _MD], "the inherited workbook is not re-delivered"
    texts = [item["text"] for item in payloads if item.get("type", "text") == "text"]
    summary = next(text for text in texts if "রিপোর্ট ও ৯০ দিনের" in text)
    assert "অপরিবর্তিত রাখা হয়েছে" in summary and _XLSX in summary
    assert all("সম্পূর্ণ হয়নি" not in text for text in texts)


async def test_missing_requested_deliverable_keeps_failure(
    fake_deps: Any, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = "task-cont-2"
    workbook = _write(results_dir / slug / _XLSX, b"PK\x03\x04 inherited workbook")
    plan = _write(results_dir / slug / _MD, b"# 90 day plan\n")
    payload = _manifest_payload(
        [workbook, plan],
        checks=_incident_checks(pdf_ok=False),  # the PDF is still missing
        exit_code=0,
        summary="রিপোর্ট বাকি আছে।",
    )
    (results_dir / slug / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=0)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    inherited = [
        {
            "path": f"/workspace/{_XLSX}",
            "size": workbook["size"],
            "sha256": workbook["sha256"],
            "verified": True,
        }
    ]
    seed = tmp_path / "seed2"
    seed.mkdir()
    (seed / _XLSX).write_bytes((results_dir / slug / _XLSX).read_bytes())

    await agent_tasks.run_resumed_agent_task(
        fake_deps,
        OWNER_ID,
        _source_snapshot(),
        new_slug=slug,
        seed_dir=seed,
        prompt="Continue the task.",
        inherited_artifacts=inherited,
    )

    snapshot = await task_records.snapshot(fake_deps, slug, OWNER_ID)
    assert snapshot is not None and snapshot.status == "failed"
    texts = [
        item["text"]
        for item in await _outbox_payloads(fake_deps)
        if item.get("type", "text") == "text"
    ]
    assert any("সম্পূর্ণ হয়নি" in text for text in texts)


async def test_non_clean_session_with_inherited_exemption_is_not_success(
    fake_deps: Any, monkeypatch, tmp_path: Path
) -> None:
    """A genuine worker error (exit 1, no context markers) stays a failure."""

    _, _, results_dir = _configure(monkeypatch, tmp_path)
    slug = "task-cont-3"
    workbook = _write(results_dir / slug / _XLSX, b"PK\x03\x04 inherited workbook")
    pdf = _write(results_dir / slug / _PDF, b"%PDF-1.3 synthetic")
    plan = _write(results_dir / slug / _MD, b"# plan\n")
    payload = _manifest_payload(
        [workbook, pdf, plan],
        checks=_incident_checks(),
        exit_code=1,
        error="hermes exited 1 (result frame 1)",
        final_text="tool crashed unexpectedly",
    )
    (results_dir / slug / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=1)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    inherited = [
        {
            "path": f"/workspace/{_XLSX}",
            "size": workbook["size"],
            "sha256": workbook["sha256"],
            "verified": True,
        }
    ]
    seed = tmp_path / "seed3"
    seed.mkdir()
    (seed / _XLSX).write_bytes((results_dir / slug / _XLSX).read_bytes())

    await agent_tasks.run_resumed_agent_task(
        fake_deps,
        OWNER_ID,
        _source_snapshot(),
        new_slug=slug,
        seed_dir=seed,
        prompt="Continue the task.",
        inherited_artifacts=inherited,
    )

    snapshot = await task_records.snapshot(fake_deps, slug, OWNER_ID)
    assert snapshot is not None and snapshot.status == "failed"
