"""22 Dec 2026 incident fixes: ACK dedupe, bounded continuation, artifact
dedupe, XLSX formula validation and runner packaging.

Evidence: production tasks ``task-b915561971ae4931`` (partial, context reset,
auto-continued) and ``task-dc1219dbfc7a342b`` (validated with context reset)
between 08:27 and 09:07 UTC. Owner-visible defects: two identical start
acknowledgements after answering the clarification questions, the same
``usa_wholesale_business_plan.md`` delivered by both attempts, an automatic
continuation chain with no durable bound, and a workbook validator that only
checked OOXML structure (no formula validation).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio

from apps import agent_tasks, clarifications, natural_language, task_records
from apps.integration_demo import LifecycleHarness
from apps.task_records import TaskSnapshot

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ra: Any = _load_module(
    "sahayak_acceptance_runner_dec22", ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py"
)
runner: Any = _load_module(
    "railway_sandbox_task_runner_dec22", ROOT / "scripts" / "railway_sandbox_task_runner.py"
)


# ── 1. duplicate ACK prevention ───────────────────────────────────────────


def _pending(questions: tuple[str, ...] = ("বাজেট কত?", "কোন ক্যাটাগরি?")) -> Any:
    return clarifications.PendingClarification(
        intent="আমার ব্যবসার জন্য একটি রোডম্যাপ ও স্প্রেডশিট বানাও",
        questions=questions,
        created_at=0.0,
        expires_at=10**12,
    )


async def test_answer_resume_returns_task_acknowledgement(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resume path owns no reply: the launcher's durable ack is the only one."""

    await clarifications.save_pending(
        fake_deps, "12345", "আমার ব্যবসার জন্য একটি রোডম্যাপ ও স্প্রেডশিট বানাও", ("বাজেট?",)
    )
    scheduled: list[str] = []
    monkeypatch.setattr(agent_tasks, "agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        agent_tasks, "schedule_agent_task", lambda _deps, _chat, prompt: scheduled.append(prompt)
    )

    reply = await natural_language.handle_owner_text(
        fake_deps, "12345", "বাজেট $15k, হোম অ্যান্ড কিচেন ক্যাটাগরি"
    )

    assert isinstance(reply, agent_tasks.AgentTaskAcknowledgement)
    assert reply == agent_tasks.TASK_ACK
    assert len(scheduled) == 1 and "$15k" in scheduled[0]


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> Any:
    instance = LifecycleHarness(tmp_path / "dec22-ack.db")
    await instance.start()
    try:
        yield instance
    finally:
        await instance.close()


async def test_answer_does_not_send_a_generic_reply_plus_task_ack(
    harness: LifecycleHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: one owner-visible ack, produced only by the task launcher."""

    await clarifications.save_pending(
        harness.deps,
        harness.owner_telegram_id,
        "আমার ব্যবসার জন্য একটি রোডম্যাপ ও স্প্রেডশিট বানাও",
        ("বাজেট?",),
    )
    scheduled: list[str] = []
    monkeypatch.setattr(agent_tasks, "agent_task_enabled", lambda _deps: True)
    monkeypatch.setattr(
        agent_tasks, "schedule_agent_task", lambda _deps, _chat, prompt: scheduled.append(prompt)
    )

    turn = await harness.send("বাজেট $15k, হোম অ্যান্ড কিচেন ক্যাটাগরি")

    assert scheduled, "the resumed task was scheduled"
    assert turn.replies == [], "no generic reply may race the launcher's acknowledgement"


# ── 2. bounded automatic continuation ─────────────────────────────────────


def _exhausted_manifest() -> Any:
    return agent_tasks.RunnerManifest.model_validate(
        {
            "ok": False,
            "summary": "partial",
            "artifacts": [],
            "spend": {},
            "hermes": {
                "exit_code": 1,
                "error": None,
                "final_text": "Session auto-reset after the context window filled.",
            },
        }
    )


def _snapshot(
    *,
    status: str = "failed",
    depth: int = 0,
    artifacts: tuple[dict[str, Any], ...] = (),
    inherited: frozenset[str] = frozenset(),
) -> TaskSnapshot:
    return TaskSnapshot(
        task_id="task-src",
        chat_id="12345",
        goal="prepare deliverables",
        status=status,
        progress=(),
        partial=status == "failed",
        artifacts=artifacts,
        error="task_failed",
        cancel_requested=False,
        continuation_depth=depth,
        inherited_hashes=inherited,
    )


def _artifact(sha: str, size: int = 10) -> dict[str, Any]:
    return {"path": f"/work/{sha[:6]}.md", "size": size, "sha256": sha, "verified": True}


def test_continuation_allowed_with_strict_new_progress() -> None:
    manifest = _exhausted_manifest()
    snapshot = _snapshot(artifacts=(_artifact("a" * 64),))
    assert agent_tasks._continuation_skip_reason(snapshot, manifest) is None


def test_continuation_refused_when_only_inherited_artifacts() -> None:
    manifest = _exhausted_manifest()
    snapshot = _snapshot(artifacts=(_artifact("a" * 64),), inherited=frozenset({"a" * 64}))
    assert agent_tasks._continuation_skip_reason(snapshot, manifest) == "no_verified_new_progress"


def test_continuation_refused_at_chain_bound() -> None:
    manifest = _exhausted_manifest()
    snapshot = _snapshot(depth=1, artifacts=(_artifact("b" * 64),))
    assert agent_tasks._continuation_skip_reason(snapshot, manifest) == "continuation_bound_reached"


def test_continuation_refused_for_success_and_non_context_failures() -> None:
    manifest = _exhausted_manifest()
    assert (
        agent_tasks._continuation_skip_reason(
            _snapshot(status="succeeded", artifacts=(_artifact("c" * 64),)), manifest
        )
        == "not_failed"
    )
    plain_failure = agent_tasks.RunnerManifest.model_validate(
        {
            "ok": False,
            "summary": "boom",
            "artifacts": [],
            "spend": {},
            "hermes": {"exit_code": 143, "final_text": ""},
        }
    )
    assert (
        agent_tasks._continuation_skip_reason(
            _snapshot(artifacts=(_artifact("d" * 64),)), plain_failure
        )
        == "not_context_exhausted"
    )


def test_continuation_budget_env_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAHAYAK_TASK_MAX_CONTINUATIONS", raising=False)
    assert agent_tasks._max_continuations() == 1
    monkeypatch.setenv("SAHAYAK_TASK_MAX_CONTINUATIONS", "0")
    assert agent_tasks._max_continuations() == 0
    monkeypatch.setenv("SAHAYAK_TASK_MAX_CONTINUATIONS", "9")
    assert agent_tasks._max_continuations() == 3
    monkeypatch.setenv("SAHAYAK_TASK_MAX_CONTINUATIONS", "junk")
    assert agent_tasks._max_continuations() == 1


async def test_seed_resumed_state_persists_recovery_bookkeeping(fake_deps: Any) -> None:
    source = _snapshot(artifacts=(_artifact("e" * 64),), inherited=frozenset({"e" * 64}))
    await task_records.create_or_touch(fake_deps, "task-src", "12345", source.goal)
    await task_records.create_or_touch(fake_deps, "task-child", "12345", source.goal)
    await task_records.seed_resumed_state(
        fake_deps,
        "task-child",
        source,
        artifacts=({"path": "/workspace/plan.md", "size": 10, "sha256": "f" * 64},),
    )
    child = await task_records.snapshot(fake_deps, "task-child", "12345")
    assert child is not None
    assert child.continuation_depth == 1
    assert child.inherited_hashes == frozenset({"f" * 64})


# ── 3. duplicate artifact prevention ──────────────────────────────────────


def _manifest_artifact(path: Path, content: bytes) -> agent_tasks.ManifestArtifact:
    return agent_tasks.ManifestArtifact(
        path=path, size=len(content), sha256=hashlib.sha256(content).hexdigest()
    )


def test_inherited_artifacts_are_not_redelivered(tmp_path: Path) -> None:
    plan_path = tmp_path / "usa_wholesale_business_plan.md"
    plan_path.write_text("# plan\n", encoding="utf-8")
    xlsx_path = tmp_path / "investment_plans.xlsx"
    xlsx_path.write_bytes(b"PK\x03\x04 new")
    plan = _manifest_artifact(plan_path, plan_path.read_bytes())
    xlsx = _manifest_artifact(xlsx_path, xlsx_path.read_bytes())
    inherited = [
        {
            "path": "/workspace/usa_wholesale_business_plan.md",
            "size": plan.size,
            "sha256": plan.sha256,
            "verified": True,
        }
    ]

    fresh = agent_tasks._new_artifacts_only([plan, xlsx], inherited)

    assert [artifact.path.name for artifact in fresh] == ["investment_plans.xlsx"]
    # Without inheritance bookkeeping nothing is filtered.
    assert agent_tasks._new_artifacts_only([plan, xlsx], None) == [plan, xlsx]
    assert agent_tasks._new_artifacts_only([plan, xlsx], []) == [plan, xlsx]


def test_identical_new_file_with_different_hash_is_delivered(tmp_path: Path) -> None:
    """Same name, new content is a genuine revision and must be delivered."""

    path = tmp_path / "report.md"
    path.write_text("# revised\n", encoding="utf-8")
    artifact = _manifest_artifact(path, path.read_bytes())
    inherited = [
        {
            "path": "/workspace/report.md",
            "size": artifact.size,
            "sha256": "0" * 64,
            "verified": True,
        }
    ]
    assert agent_tasks._new_artifacts_only([artifact], inherited) == [artifact]


# ── 4. Excel formula validation ───────────────────────────────────────────

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    "</Types>"
)
_WORKBOOK = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<sheets><sheet name="Budget" sheetId="1" r:id="rId1" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
    "</sheets></workbook>"
)


def _xlsx_bytes(sheet_xml: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("xl/workbook.xml", _WORKBOOK)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buffer.getvalue()


def _sheet(rows: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{rows}</sheetData></worksheet>"
    )


def test_formula_validation_accepts_valid_workbook(tmp_path: Path) -> None:
    path = tmp_path / "budget.xlsx"
    path.write_bytes(
        _xlsx_bytes(
            _sheet(
                '<row r="2"><c r="A2" t="inlineStr"><is><t>Inventory</t></is></c>'
                '<c r="B2"><v>5000</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>Shipping</t></is></c>'
                '<c r="B3"><v>1200</v></c></row>'
                '<row r="4"><c r="A4" t="inlineStr"><is><t>Total</t></is></c>'
                '<c r="B4"><f>SUM(B2:B3)</f><v>6200</v></c></row>'
            )
        )
    )
    assert ra._xlsx_formula_issues(path, "estimated expense spreadsheet with formulas") == []


def test_formula_validation_requires_formulas_when_requested(tmp_path: Path) -> None:
    path = tmp_path / "values_only.xlsx"
    path.write_bytes(_xlsx_bytes(_sheet('<row r="2"><c r="B2"><v>6200</v></c></row>')))
    issues = ra._xlsx_formula_issues(path, "formula-based investment spreadsheet")
    assert issues and "has none" in issues[0]
    # Not requested: a value-only sheet is fine.
    assert ra._xlsx_formula_issues(path, "an invoice template") == []


def test_formula_validation_rejects_self_reference_and_unbalanced(tmp_path: Path) -> None:
    self_ref = tmp_path / "self.xlsx"
    self_ref.write_bytes(
        _xlsx_bytes(
            _sheet(
                '<row r="2"><c r="B2"><v>10</v></c></row>'
                '<row r="3"><c r="B3"><v>20</v></c></row>'
                '<row r="4"><c r="B4"><f>SUM(B2:B4)</f></c></row>'
            )
        )
    )
    issues = ra._xlsx_formula_issues(self_ref, "formula budget")
    assert any("own cell" in issue for issue in issues)

    unbalanced = tmp_path / "unbalanced.xlsx"
    unbalanced.write_bytes(_xlsx_bytes(_sheet('<row r="4"><c r="B4"><f>SUM(B2:B3</f></c></row>')))
    assert any("unbalanced" in issue for issue in ra._xlsx_formula_issues(unbalanced, "formula"))


def test_validate_task_reports_formula_check(tmp_path: Path) -> None:
    task_dir = tmp_path / "task_custom"
    task_dir.mkdir()
    good = _xlsx_bytes(_sheet('<row r="4"><c r="B4"><f>SUM(B2:B3)</f><v>6200</v></c></row>'))
    (task_dir / "plans.xlsx").write_bytes(good)
    task = ra.AcceptanceTask(
        number=0,
        key="custom",
        title="Custom task",
        prompt="Estimated Expense Spreadsheet বানাও যাতে সঠিক Excel formula থাকে।",
        is_custom=True,
    )
    ok, checks = ra.validate_task(task, task_dir, None)
    by_name = {check.name: check for check in checks}
    assert "custom:plans.xlsx:formulas" in by_name
    assert by_name["custom:plans.xlsx:formulas"].ok is True
    assert ok is True

    (task_dir / "plans.xlsx").write_bytes(
        _xlsx_bytes(_sheet('<row r="4"><c r="B4"><v>6200</v></c></row>'))
    )
    ok, checks = ra.validate_task(task, task_dir, None)
    by_name = {check.name: check for check in checks}
    assert by_name["custom:plans.xlsx:formulas"].ok is False
    assert ok is False


# ── 5. acceptance runner packaging ────────────────────────────────────────


def test_acceptance_runner_is_packaged_for_the_sandbox() -> None:
    sources = {str(target): source for source, target in runner._sandbox_script_sources()}
    assert sources.get("/opt/sahayak/run_acceptance.py") == (
        ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py"
    )
    assert sources.get("/opt/sahayak/sandbox_checkpoint_task.py") == (
        ROOT / "deploy" / "railway" / "sandbox_checkpoint_task.py"
    )
    for source in sources.values():
        assert source.is_file(), f"missing packaged sandbox script: {source}"
    # The checkpoint wrapper executes the shipped copy, never a stale baked-in one.
    wrapper = (ROOT / "deploy" / "railway" / "sandbox_checkpoint_task.py").read_text(
        encoding="utf-8"
    )
    assert 'RUNNER = Path("/opt/sahayak/run_acceptance.py")' in wrapper
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "!deploy/phase05-acceptance/run_acceptance.py" in dockerignore
    # The runner refreshes both scripts into the sandbox on every run.
    runner_source = (ROOT / "scripts" / "railway_sandbox_task_runner.py").read_text(
        encoding="utf-8"
    )
    assert "_ship_sandbox_scripts(sandbox)" in runner_source


def test_formula_check_ships_with_the_runner_snapshot(tmp_path: Path) -> None:
    """The deployed file itself carries the formula validator (not only the repo copy)."""

    text = (ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py").read_text(
        encoding="utf-8"
    )
    assert "def _xlsx_formula_issues(" in text
    assert "custom:{rel}:formulas" in text
    assert "references its own cell" in text
