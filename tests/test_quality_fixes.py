"""Quality & reliability fixes after the 22 Dec Amazon audit.

Covers:
- cumulative chain inventory across continuation attempts + completion record;
- snap_state source counting / coverage / failed-source summaries;
- functional spreadsheet validation: numeric typing, independent formula
  evaluation, verification checks and runner formula issues.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from apps import agent_tasks, task_records
from apps.task_records import TaskSnapshot
from tests.conftest import OWNER_ID, SpyingQueue
from tests.test_agent_tasks import (  # noqa: F401
    FakeProcess,
    _configure,
    _outbox_payloads,
)
from tests.test_context_architecture import _load_module

ROOT = Path(__file__).resolve().parents[1]
GEN_PATH = ROOT / "deploy" / "phase05-acceptance" / "sahayak_workbook.py"

ra: Any = _load_module(
    "sahayak_acceptance_runner_quality",
    ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py",
)
sc: Any = _load_module(
    "sahayak_sheetcalc_quality", ROOT / "deploy" / "phase05-acceptance" / "sahayak_sheetcalc.py"
)


def _gen(spec: dict[str, Any], cwd: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    spec_path = cwd / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GEN_PATH), str(spec_path), *extra],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


# ── chain inventory + completion record ───────────────────────────────────


def _artifact(path: Path, content: bytes) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {
        "path": str(path.resolve()),
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


async def test_chain_inventory_carries_across_continuation_depth_two(
    fake_deps: Any, tmp_path: Path
) -> None:
    results = tmp_path / "results"
    source_dir = results / "task-parent"
    grand = _artifact(source_dir / "grand_parent.md", b"grandparent notes")
    pdf = _artifact(source_dir / "report.pdf", b"%PDF-1.3 parent")
    new = _artifact(source_dir / "plan.md", b"new plan")

    parent = TaskSnapshot(
        task_id="task-parent",
        chat_id=OWNER_ID,
        goal="goal",
        status="failed",
        progress=(),
        partial=True,
        artifacts=(
            {
                "path": str(source_dir / "report.pdf"),
                "size": pdf["size"],
                "sha256": pdf["sha256"],
                "verified": True,
            },
        ),
        error=None,
        cancel_requested=False,
        chain_inventory=(
            {"name": "grand_parent.md", "size": grand["size"], "sha256": grand["sha256"]},
            {"name": "report.pdf", "size": pdf["size"], "sha256": pdf["sha256"]},
        ),
    )
    seed, inherited, _checkpoint = agent_tasks._stage_resume_seed(results, "task-child", parent)
    inherited_sha = {item["sha256"] for item in inherited}
    assert grand["sha256"] in inherited_sha, "grandparent artifact must be seeded at depth 2"
    assert pdf["sha256"] in inherited_sha
    assert (seed / "grand_parent.md").read_bytes() == b"grandparent notes"

    # seed_resumed_state persists the chain inventory; the child's own new
    # artifact then joins the cumulative inventory.
    await task_records.create_or_touch(fake_deps, "task-parent", OWNER_ID, "goal")
    await task_records.create_or_touch(fake_deps, "task-child", OWNER_ID, "goal")
    await task_records.seed_resumed_state(fake_deps, "task-child", parent, artifacts=inherited)
    child = await task_records.snapshot(fake_deps, "task-child", OWNER_ID)
    assert child is not None
    assert {item["name"] for item in child.chain_inventory} == {"grand_parent.md", "report.pdf"}
    await task_records.mark_succeeded(
        fake_deps,
        "task-child",
        "done",
        [{"path": str(source_dir / "plan.md"), "size": new["size"], "sha256": new["sha256"]}],
    )
    child_done = await task_records.snapshot(fake_deps, "task-child", OWNER_ID)
    assert child_done is not None
    assert {item["name"] for item in child_done.chain_inventory} == {
        "grand_parent.md",
        "report.pdf",
        "plan.md",
    }


def test_completion_record_separates_delivery_execution_and_validation() -> None:
    manifest = agent_tasks.RunnerManifest.model_validate(
        {
            "ok": True,
            "summary": "done",
            "artifacts": [],
            "spend": {},
            "hermes": {"exit_code": 0, "error": None, "final_text": "done"},
            "validation": {
                "ok": True,
                "checks": [
                    {"name": "custom:artifacts", "ok": True},
                    {"name": "validation:all", "ok": True},
                ],
            },
        }
    )
    clean = agent_tasks._completion_record(
        manifest,
        delivered=["report.pdf"],
        inherited_artifacts=[{"path": "/workspace/workbook.xlsx", "size": 1, "sha256": "a"}],
    )
    assert clean["deliverables_delivered"] is True
    assert clean["session_execution"] == "clean"
    assert clean["validation_ok"] is True
    assert clean["content_verification"] == "validated"
    assert clean["delivered_new"] == ["report.pdf"]
    assert clean["reused_inherited"] == ["workbook.xlsx"]

    partial = agent_tasks._completion_record(
        manifest.model_copy(
            update={
                "hermes": {"exit_code": 1, "error": None, "final_text": "Session auto-reset"},
                "validation": {
                    "ok": False,
                    "checks": [{"name": "custom:requested_pdf", "ok": False}],
                },
            }
        ),
        delivered=["notes.md"],
        inherited_artifacts=None,
        partial=True,
    )
    assert partial["partial"] is True
    assert partial["session_execution"] == "context_reset"
    assert partial["validation_ok"] is False
    assert partial["content_verification"] == "partial"


async def test_success_path_stores_completion_record(
    fake_deps: Any, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    prompt = "একটি রিপোর্ট বানাও"
    slug = agent_tasks._task_slug(OWNER_ID, prompt)
    report = _artifact(results_dir / slug / "report.md", b"# report\n")
    payload = {
        "ok": True,
        "status": "completed",
        "summary": "রিপোর্ট তৈরি হয়েছে।",
        "artifacts": [report],
        "spend": {},
        "hermes": {"exit_code": 0, "error": None, "final_text": "done"},
        "validation": {"ok": True, "checks": [{"name": "custom:artifacts", "ok": True}]},
    }
    (results_dir / slug / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=0)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    await agent_tasks.run_agent_task(fake_deps, OWNER_ID, "একটি রিপোর্ট বানাও")

    snapshot = await task_records.snapshot(fake_deps, slug, OWNER_ID)
    assert snapshot is not None and snapshot.status == "succeeded"
    async with fake_deps.session_factory() as session:
        from core.db.models import Task

        row = await session.get(Task, slug)
        assert row is not None and isinstance(row.result, dict)
        completion = row.result["completion"]
    assert completion["deliverables_delivered"] is True
    assert completion["session_execution"] == "clean"
    assert completion["validation_ok"] is True
    assert completion["delivered_new"] == ["report.md"]


# ── snap_state: sources counting, coverage, failed sources ────────────────


def test_snap_state_counts_sources_coverage_and_failures(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-s"
    state = task_dir / "state"
    state.mkdir(parents=True)
    # Single-object line (the audited worker's format) holding two sources.
    (state / "sources.jsonl").write_text(
        json.dumps(
            {
                "sources": [
                    {"url": "https://a.test", "title": "A"},
                    {"url": "https://b.test", "title": "B"},
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (state / "failed_sources.jsonl").write_text(
        '{"url": "https://blocked.test", "status": 403}\n{"url": "https://gone.test", "status": 404}\n',
        encoding="utf-8",
    )
    (state / "coverage.json").write_text(
        json.dumps(
            {
                "requirements": [
                    {"id": "roadmap", "status": "covered", "evidence": ["https://a.test"]},
                    {"id": "supplier_plan", "status": "partial", "evidence": []},
                    {"id": "market_data", "status": "unavailable", "evidence": []},
                ]
            }
        ),
        encoding="utf-8",
    )
    summary = ra.snap_state(task_dir)
    assert summary["sources_count"] == 2
    assert summary["failed_sources_count"] == 2
    assert summary["coverage"] == {
        "total": 3,
        "covered": 1,
        "partial": 1,
        "unavailable": 1,
        "uncovered": ["supplier_plan", "market_data"],
    }
    # Classic one-object-per-line file also counts.
    (state / "sources.jsonl").write_text(
        '{"url": "https://a.test"}\n{"url": "https://b.test"}\n{"url": "https://c.test"}\n',
        encoding="utf-8",
    )
    assert ra.snap_state(task_dir)["sources_count"] == 3


# ── functional spreadsheet validation ────────────────────────────────────


def test_sheetcalc_evaluates_formulas_and_editable_inputs() -> None:
    model = {
        "Inputs": {"B2": 5000, "B3": 1200, "B4": "=SUM(B2:B3)", "C2": 0.15},
        "Summary": {
            "B2": "=Inputs!B4",
            "B3": "=ROUND(B2/2,2)",
            "B4": "=IF(B2>1000,Inputs!C2,0)",
            "B5": "=B3*2",
        },
    }
    assert sc.evaluate_model(model) == []
    evaluator = sc.Evaluator(model)
    assert evaluator.cell_value("Inputs", 2, 4) == 6200
    assert evaluator.cell_value("Summary", 2, 2) == 6200
    assert evaluator.cell_value("Summary", 2, 3) == 3100
    assert evaluator.cell_value("Summary", 2, 4) == pytest.approx(0.15)
    assert evaluator.cell_value("Summary", 2, 5) == 6200

    # Editing the input changes the dependent calculations.
    changed = {name: dict(cells) for name, cells in model.items()}
    changed["Inputs"]["B2"] = 8000
    assert sc.Evaluator(changed).cell_value("Summary", 2, 2) == 9200
    assert sc.Evaluator(changed).cell_value("Summary", 2, 3) == 4600


def test_sheetcalc_detects_invalid_text_range_cycle_and_unknown_functions() -> None:
    text_sum = {
        "S": {"A1": "Item", "B1": "Amount", "B2": "$200", "B3": "$150", "B4": "=SUM(B1:B3)"}
    }
    issues = sc.evaluate_model(text_sum)
    assert issues and issues[0][0] == "S" and "text values but no numeric values" in issues[0][2]

    cycle = {"S": {"A1": "=B1+1", "B1": "=A1+1"}}
    assert any("circular reference" in message for _s, _r, message in sc.evaluate_model(cycle))

    bad_token = {"S": {"A1": 1, "B1": "=Price × Rate"}}
    assert any("unsupported token" in message for _s, _r, message in sc.evaluate_model(bad_token))

    unknown = {"S": {"A1": '=WEBSERVICE("https://x.test")'}}
    assert any("not allowed" in message for _s, _r, message in sc.evaluate_model(unknown))

    text_arith = {"S": {"A1": "hello", "B1": "=A1+1"}}
    assert any("text value" in message for _s, _r, message in sc.evaluate_model(text_arith))


def test_generator_numeric_typing_verification_and_editable_inputs(tmp_path: Path) -> None:
    spec = {
        "output": "budget.xlsx",
        "sheets": [
            {
                "name": "Budget",
                "headers": ["Item", "Amount", "Share"],
                "rows": [
                    ["Inventory", "$1,800", "60%"],
                    ["Shipping", "$200", "6.7%"],
                    ["Fees", "120", "4%"],
                ],
                "numeric": {"B2:B4": "currency", "C2:C4": "percent"},
                "formulas": {
                    "B5": "=SUM(B2:B4)",
                    "C5": "=SUM(C2:C4)",
                    "B6": "=3000-B5",
                    "C6": "=ROUND(C2*100,1)",
                },
                "number_formats": {"B6": "$#,##0.00"},
            },
            {
                "name": "Check",
                "headers": ["Metric", "Value"],
                "rows": [["Total", None]],
                "formulas": {"B2": "=Budget!B5", "B3": "=Budget!C6"},
            },
        ],
        "verification": [
            {"sheet": "Budget", "cell": "B5", "expected": 2120},
            {"sheet": "Budget", "cell": "B6", "expected": 880},
            {"sheet": "Budget", "cell": "C5", "expected": 0.707},
            {"sheet": "Budget", "cell": "C6", "expected": 60.0},
            {"sheet": "Check", "cell": "B2", "expected": 2120},
        ],
    }
    result = _gen(spec, tmp_path)
    assert result.returncode == 0, result.stdout
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["verified_checks"] == 5
    assert summary["evaluated_formulas"] == 6

    from openpyxl import load_workbook

    workbook = load_workbook(tmp_path / "budget.xlsx")
    sheet = workbook["Budget"]
    assert isinstance(sheet["B2"].value, (int, float)) and sheet["B2"].value == 1800
    assert sheet["C2"].value == pytest.approx(0.6)
    assert sheet["B2"].number_format == "$#,##0.00"
    assert sheet["C2"].number_format == "0.0%"
    assert sheet["B6"].number_format == "$#,##0.00"
    workbook.close()

    # Editable input change flows into dependent totals: change Inventory to
    # $2,300 → total 2620, remaining 380, cross-sheet total updates.
    spec["sheets"][0]["rows"][0][1] = "$2,300"
    spec["verification"] = [
        {"sheet": "Budget", "cell": "B5", "expected": 2620},
        {"sheet": "Check", "cell": "B2", "expected": 2620},
        {"sheet": "Budget", "cell": "B6", "expected": 380},
    ]
    changed = _gen(spec, tmp_path)
    assert changed.returncode == 0, changed.stdout
    assert json.loads(changed.stdout.strip())["verified_checks"] == 3


def test_generator_rejects_wrong_expected_totals_and_text_arithmetic(tmp_path: Path) -> None:
    base = {
        "output": "bad.xlsx",
        "sheets": [
            {
                "name": "S",
                "rows": [["A", 10], ["B", 20]],
                "formulas": {"B3": "=SUM(B1:B2)"},
                "numeric": {"B1:B2": "number"},
            }
        ],
        "verification": [{"sheet": "S", "cell": "B3", "expected": 999}],
    }
    result = _gen(base, tmp_path)
    assert result.returncode == 2
    assert "verification failed" in result.stdout

    text_arith = {
        "output": "bad2.xlsx",
        "sheets": [{"name": "S", "rows": [["Total", "n/a"]], "formulas": {"B2": "=B1*2"}}],
    }
    result2 = _gen(text_arith, tmp_path)
    assert result2.returncode == 2
    assert "text value" in result2.stdout

    not_numeric = {
        "output": "bad3.xlsx",
        "sheets": [{"name": "S", "rows": [["A", "Free"]], "numeric": {"B1": "currency"}}],
    }
    result3 = _gen(not_numeric, tmp_path)
    assert result3.returncode == 2
    assert "not a numeric value" in result3.stdout

    circular = {
        "output": "bad4.xlsx",
        "sheets": [{"name": "S", "formulas": {"A1": "=B1+1", "B1": "=A1+1"}}],
    }
    result4 = _gen(circular, tmp_path)
    assert result4.returncode == 2
    assert "circular reference" in result4.stdout


def test_runner_formula_validation_catches_semantic_defects(tmp_path: Path) -> None:
    # A workbook that is structurally valid OOXML but has text-formatted money,
    # an invalid formula token and a circular reference.
    from openpyxl import Workbook

    bad = Workbook()
    ws = bad.active
    ws.title = "Scenario"
    ws["A1"] = "Total"
    ws["B1"] = "$200"
    ws["B2"] = "$150"
    ws["B3"] = "=SUM(B1:B2)"  # text amounts only → range has no numeric values
    ws["C1"] = "=Price × Rate"  # invalid formula text
    ws["D1"] = "=D2+1"
    ws["D2"] = "=D1+1"  # circular
    path = tmp_path / "bad.xlsx"
    bad.save(path)

    issues = ra._xlsx_formula_issues(path, "spreadsheet with formulas")
    joined = " | ".join(issues)
    assert "no numeric values" in joined
    assert "unsupported token" in joined or "unsupported identifier" in joined
    assert "circular reference" in joined

    # A clean workbook passes.
    good = Workbook()
    wg = good.active
    wg["B1"] = 200
    wg["B2"] = 150
    wg["B3"] = "=SUM(B1:B2)"
    wg["C3"] = "=ROUND(B3/2,2)"
    good_path = tmp_path / "good.xlsx"
    good.save(good_path)
    assert ra._xlsx_formula_issues(good_path, "spreadsheet with formulas") == []
