"""Context-aware execution architecture tests (2026-12-22).

Covers the four follow-up areas requested after the 22 Dec incident:
1. staged, context-budgeted execution with durable state/ checkpointing;
2. deterministic workbook generation from structured JSON (sandboxed);
3. durable, atomic recovery claims and checkpoint-progress recognition;
4. stage-based notifications and full preservation of long owner messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from apps import agent_tasks, clarifications, task_records
from apps.task_records import TaskSnapshot
from core.channels.schema import Sender, UnifiedMessage
from core.channels.telegram import split_text
from core.db.models import Message
from tests.conftest import OWNER_ID, SpyingQueue
from tests.test_agent_tasks import (
    FakeProcess,
    _configure,
    _outbox_payloads,
)

ROOT = Path(__file__).resolve().parents[1]
GEN_PATH = ROOT / "deploy" / "phase05-acceptance" / "sahayak_workbook.py"


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ra: Any = _load_module(
    "sahayak_acceptance_runner_ctx", ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py"
)


# ── 1. deterministic workbook generator ───────────────────────────────────

_WORKBOOK_SPEC = {
    "title": "Wholesale research workbook",
    "output": "research_plan.xlsx",
    "sheets": [
        {
            "name": "Inputs",
            "headers": ["Line item", "Amount", "Note"],
            "rows": [
                ["Initial inventory", 12000, "month 1"],
                ["Shipping", 2400, "estimated 20%"],
                ["Marketing", 1500, "ads"],
            ],
            "formulas": {"B5": "=SUM(B2:B4)"},
            "inputs": ["B2:B4"],
            "widths": [26, 14, 28],
            "number_formats": {"B2:B5": "#,##0.00"},
            "validations": [{"range": "C2:C4", "values": ["Low", "Medium", "High"]}],
        },
        {
            "name": "Scenarios",
            "headers": ["Scenario", "Units", "Price", "Revenue"],
            "rows": [
                ["Conservative", 120, 30, None],
                ["Base", 300, 32, None],
                ["Optimistic", 500, 34, None],
            ],
            "formulas": {"D2": "=B2*C2", "D3": "=B3*C3", "D4": "=B4*C4", "D5": "=SUM(D2:D4)"},
        },
        {
            "name": "Summary",
            "headers": ["Metric", "Value"],
            "rows": [["Total cost", None], ["Total revenue", None], ["Margin", None]],
            "formulas": {
                "B2": "=Inputs!B5",
                "B3": "=Scenarios!D5",
                "B4": "=ROUND((B3-B2)/B3,3)",
            },
            "inputs": ["B2:B2"],
        },
    ],
    "sources": [
        {
            "title": "Controlled fixture source A",
            "url": "https://example.test/wholesale-fees",
            "note": "referral fee 15%",
        }
    ],
    "assumptions": ["All amounts in USD", "Fees estimated at 15%"],
}


def _run_generator(
    spec: dict[str, Any], cwd: Path, *extra: str, spec_path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    path = spec_path or (cwd / "spec.json")
    path.write_text(json.dumps(spec), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GEN_PATH), str(path), *extra],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def test_workbook_generator_builds_multi_sheet_formula_workbook(tmp_path: Path) -> None:
    result = _run_generator(_WORKBOOK_SPEC, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True and summary["status"] == "generated"
    assert summary["sheets"] == [
        "Inputs",
        "Scenarios",
        "Summary",
        "Sources",
        "Assumptions",
    ]
    assert summary["formulas"] == 8

    from openpyxl import load_workbook

    workbook = load_workbook(tmp_path / "research_plan.xlsx")
    assert workbook.sheetnames == summary["sheets"]
    assert workbook["Inputs"]["B5"].value == "=SUM(B2:B4)"
    assert workbook["Scenarios"]["D5"].value == "=SUM(D2:D4)"
    assert workbook["Summary"]["B4"].value == "=ROUND((B3-B2)/B3,3)"
    assert workbook["Sources"]["C2"].value == "https://example.test/wholesale-fees"
    assert workbook["Assumptions"]["A2"].value == "All amounts in USD"
    # Editable input styling and a dropdown validation are present.
    assert workbook["Inputs"]["B2"].fill.fgColor.rgb.endswith("FFF2CC")
    assert len(workbook["Inputs"].data_validations.dataValidation) == 1
    workbook.close()


def test_workbook_generator_prevents_formula_injection(tmp_path: Path) -> None:
    spec = {
        "output": "safe.xlsx",
        "sheets": [
            {
                "name": "Data",
                "headers": ["Name", "Note"],
                "rows": [["=SUM(A1:A9)", "@cmd"], ["+1+1", "-2+3"]],
            }
        ],
    }
    result = _run_generator(spec, tmp_path)
    assert result.returncode == 0, result.stdout
    from openpyxl import load_workbook

    workbook = load_workbook(tmp_path / "safe.xlsx")
    cell = workbook["Data"]["A2"]
    assert cell.value == "=SUM(A1:A9)"
    assert cell.data_type == "s", "a text value must never become a live formula"
    with zipfile.ZipFile(tmp_path / "safe.xlsx") as archive:
        sheet_xml = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
    assert "<f>" not in sheet_xml and "<f " not in sheet_xml
    workbook.close()


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"sheets": [{"name": "S", "formulas": {"B2": "=SUM(B2:B3)"}}]},
        {"sheets": [{"name": "S", "formulas": {"B2": "=WEBSERVICE(A1)"}}]},
        {"sheets": [{"name": "S", "formulas": {"B2": "=SUM([external.xlsx]A1)"}}]},
        {"sheets": [{"name": "S", "formulas": {"B2": "=SUM(S2?x)"}}]},
        {"output": "../escape.xlsx", "sheets": [{"name": "S"}]},
        {"sheets": [{"name": "S", "rows": [["=1", float("inf")]]}]},
        {"sheets": [{"name": "S", "rows": [["only-text"], 5]}]},
        {"sheets": [{"name": "Bad/Name"}]},
        {"sheets": []},
        {"sheets": [{"name": "S"}], "unexpected": True},
    ],
)
def test_workbook_generator_rejects_unsafe_specs(tmp_path: Path, bad_spec: dict[str, Any]) -> None:
    result = _run_generator(bad_spec, tmp_path)
    assert result.returncode == 2, result.stdout
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["ok"] is False and payload["status"] == "invalid_spec"
    assert not (tmp_path / "escape.xlsx").exists()
    assert not (tmp_path / "workbook.xlsx").exists()


def test_workbook_generator_if_missing_skips_valid_and_repairs_corrupt(tmp_path: Path) -> None:
    first = _run_generator(_WORKBOOK_SPEC, tmp_path)
    assert first.returncode == 0
    again = _run_generator(_WORKBOOK_SPEC, tmp_path, "--if-missing")
    assert again.returncode == 0
    assert json.loads(again.stdout.strip())["status"] == "skipped"
    (tmp_path / "research_plan.xlsx").write_bytes(b"PK\x03\x04 truncated")
    repaired = _run_generator(_WORKBOOK_SPEC, tmp_path, "--if-missing")
    assert repaired.returncode == 0
    assert json.loads(repaired.stdout.strip())["status"] == "generated"
    # A workbook whose formula references its own cell (the 22 Dec failure)
    # is also treated as invalid and repaired deterministically from the spec.
    from openpyxl import load_workbook

    book = load_workbook(tmp_path / "research_plan.xlsx")
    book["Inputs"]["B5"] = "=SUM(B2:B5)"
    book.save(tmp_path / "research_plan.xlsx")
    book.close()
    repaired_formula = _run_generator(_WORKBOOK_SPEC, tmp_path, "--if-missing")
    assert repaired_formula.returncode == 0
    assert json.loads(repaired_formula.stdout.strip())["status"] == "generated"
    book = load_workbook(tmp_path / "research_plan.xlsx")
    assert book["Inputs"]["B5"].value == "=SUM(B2:B4)"
    book.close()


# ── 2. runner state protocol + deterministic hook ─────────────────────────


def _custom_task(prompt: str) -> Any:
    return ra.AcceptanceTask(
        number=0, key="custom", title="Custom task", prompt=prompt, is_custom=True
    )


def test_execution_prompt_carries_stage_and_context_protocol() -> None:
    prompt = ra.execution_prompt(
        _custom_task("Create a research workbook with formulas and a summary.")
    )
    assert "STAGE AND CONTEXT PROTOCOL" in prompt
    assert "/workspace/state/progress.json" in prompt
    assert "/workspace/state/sources.jsonl" in prompt
    assert "sahayak_workbook.py" in prompt
    assert "continue from the first unfinished stage" in prompt.lower()


def test_runner_excludes_state_from_artifacts_and_reports_state(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-demo"
    task_dir.mkdir()
    # A real workbook (so the formula validator runs) + internal state files.
    _run_generator(_WORKBOOK_SPEC, task_dir, spec_path=tmp_path / "spec.json")
    state = task_dir / "state"
    state.mkdir()
    (state / "requirements.json").write_text(
        json.dumps({"original_request": "long owner request"}), encoding="utf-8"
    )
    (state / "workbook_spec.json").write_text(json.dumps(_WORKBOOK_SPEC), encoding="utf-8")
    (state / "sources.jsonl").write_text(
        '{"url": "https://example.test/a", "title": "A"}\n'
        '{"url": "https://example.test/b", "title": "B"}\n',
        encoding="utf-8",
    )
    (state / "progress.json").write_text(
        json.dumps(
            {
                "stages": [
                    {"id": "requirements", "status": "done", "summary": "parsed"},
                    {"id": "research", "status": "done", "summary": "4 sources"},
                    {"id": "artifacts", "status": "in_progress", "summary": "rendering"},
                ],
                "remaining": ["verify workbook"],
            }
        ),
        encoding="utf-8",
    )
    files = ra.scan_collected_files(task_dir)
    assert [entry["path"] for entry in files] == ["research_plan.xlsx"]

    summary = ra.snap_state(task_dir)
    assert summary["stages_done"] == ["requirements", "research"]
    assert summary["stages_pending"] == ["artifacts"]
    assert summary["sources_count"] == 2
    assert summary["has_requirements"] is True and summary["has_workbook_spec"] is True
    assert len(summary["stage_signature"]) == 16

    task = _custom_task("Create an Excel research workbook with formulas and scenarios.")
    ok, checks = ra.validate_task(task, task_dir, None)
    names = {check.name: check for check in checks}
    assert names["custom:research_plan.xlsx:formulas"].ok is True
    assert names["custom:artifacts"].detail == "1/1 non-empty artifact(s)"
    assert ok is True


def test_railway_image_packages_the_workbook_generator_and_runner_scripts() -> None:
    dockerfile = (ROOT / "Dockerfile.railway").read_text(encoding="utf-8")
    assert (
        "COPY --chown=10001:10001 deploy/phase05-acceptance/sahayak_workbook.py"
        " /app/deploy/phase05-acceptance/sahayak_workbook.py"
    ) in dockerfile
    assert "deploy/phase05-acceptance/run_acceptance.py" in dockerfile
    assert "deploy/phase05-acceptance/sahayak_sheetcalc.py" in dockerfile
    assert "deploy/railway/sandbox_checkpoint_task.py" in dockerfile
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "!deploy/phase05-acceptance/sahayak_workbook.py" in dockerignore
    assert "!deploy/phase05-acceptance/sahayak_sheetcalc.py" in dockerignore


def test_generator_ships_into_the_worker_writable_state_dir() -> None:
    # The worker container runs as UID 10001 and cannot mkdir under /opt, so
    # the generator is copied into the internal state/ working-memory dir.
    assert ra.WORKER_WORKBOOK_GENERATOR == "/workspace/state/sahayak_workbook.py"
    assert ra.WORKBOOK_GENERATOR == "/opt/sahayak/sahayak_workbook.py"
    assert ra.ensure_generator_dir_argv("c1") == [
        "docker",
        "exec",
        "c1",
        "mkdir",
        "-p",
        "/workspace/state",
    ]
    assert ra.copy_generator_argv("c1") == [
        "docker",
        "cp",
        "/opt/sahayak/sahayak_workbook.py",
        "c1:/workspace/state/sahayak_workbook.py",
    ]


def test_try_deterministic_workbook_maps_generator_results() -> None:
    def fake_runner(payload: dict[str, Any] | str, returncode: int = 0) -> Any:
        def _run(argv: list[str], timeout: float | None = None) -> Any:
            assert argv[:3] == ["docker", "exec", "-w"]
            assert ra.WORKER_WORKBOOK_GENERATOR in argv
            assert argv[-2] == "/workspace/state/workbook_spec.json"
            assert argv[-1] == "--if-missing"
            stdout = payload if isinstance(payload, str) else json.dumps(payload)
            return subprocess.CompletedProcess(argv, returncode, stdout, "")

        return _run

    assert (
        ra.try_deterministic_workbook("c", runner=fake_runner({"ok": True, "status": "generated"}))
        == "deterministic_workbook_generated"
    )
    assert (
        ra.try_deterministic_workbook("c", runner=fake_runner({"ok": True, "status": "skipped"}))
        == "deterministic_workbook_skipped_existing_valid"
    )
    assert (
        ra.try_deterministic_workbook(
            "c", runner=fake_runner({"ok": False, "status": "invalid_spec"})
        )
        == "deterministic_workbook_invalid_spec"
    )
    assert (
        ra.try_deterministic_workbook("c", runner=fake_runner("not-json", returncode=2))
        == "workbook_generator_no_result"
    )


# ── 3. app-side: state, recovery, notifications, clarification ────────────


def test_internal_state_artifacts_are_never_delivered(tmp_path: Path) -> None:
    def artifact(name: str, content: bytes = b"data") -> agent_tasks.ManifestArtifact:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return agent_tasks.ManifestArtifact(
            path=path, size=len(content), sha256=hashlib.sha256(content).hexdigest()
        )

    artifacts = [
        artifact("state/progress.json"),
        artifact("state/requirements.json"),
        artifact("state/sources.jsonl"),
        artifact("workbook_spec.json"),
        artifact("report.md"),
        artifact("research_plan.xlsx", b"PK\x03\x04data"),
    ]
    delivered = agent_tasks._telegram_delivery_artifacts(
        artifacts, "deliver report.md and research_plan.xlsx (json state)"
    )
    assert [item.path.name for item in delivered] == ["report.md", "research_plan.xlsx"]


def test_resume_ack_names_completed_and_pending_stages() -> None:
    snapshot = TaskSnapshot(
        task_id="task-src",
        chat_id="12345",
        goal="prepare deliverables",
        status="failed",
        progress=(),
        partial=True,
        artifacts=(),
        error=None,
        cancel_requested=False,
        stages_done=("requirements", "research"),
        stages_pending=("synthesis", "artifacts"),
    )
    text = agent_tasks._resume_ack_text(snapshot)
    assert text.startswith(agent_tasks.RESUME_ACK)
    assert "সম্পন্ন ধাপ: requirements, research" in text
    assert "বাকি ধাপ: synthesis, artifacts" in text
    plain = TaskSnapshot(
        task_id="task-x",
        chat_id="12345",
        goal="g",
        status="failed",
        progress=(),
        partial=False,
        artifacts=(),
        error=None,
        cancel_requested=False,
    )
    assert agent_tasks._resume_ack_text(plain) == agent_tasks.RESUME_ACK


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


def test_validated_checkpoint_advance_allows_continuation() -> None:
    manifest = _exhausted_manifest()
    advanced = TaskSnapshot(
        task_id="task-src",
        chat_id="12345",
        goal="g",
        status="failed",
        progress=(),
        partial=True,
        artifacts=(),
        error="task_failed",
        cancel_requested=False,
        stage_signature="sig-new",
        stages_done=("requirements", "research"),
        stages_pending=("synthesis", "artifacts"),
        inherited_stage_signature="sig-old",
        inherited_stages_done=("requirements",),
    )
    assert agent_tasks._continuation_skip_reason(advanced, manifest) is None

    inherited_only = TaskSnapshot(
        task_id="task-src",
        chat_id="12345",
        goal="g",
        status="failed",
        progress=(),
        partial=True,
        artifacts=(),
        error="task_failed",
        cancel_requested=False,
        stage_signature="sig-old",
        stages_done=("requirements",),
        stages_pending=("research", "synthesis", "artifacts"),
        inherited_stage_signature="sig-old",
        inherited_stages_done=("requirements",),
    )
    assert (
        agent_tasks._continuation_skip_reason(inherited_only, manifest)
        == "no_verified_new_progress"
    )


async def test_autocontinue_claim_is_atomic_under_concurrency(fake_deps: Any) -> None:
    await task_records.create_or_touch(fake_deps, "task-race", "12345", "goal")
    results = await asyncio.gather(
        task_records.autocontinue_started(fake_deps, "task-race", "task-c1"),
        task_records.autocontinue_started(fake_deps, "task-race", "task-c2"),
    )
    assert sum(1 for value in results if value is True) == 1
    assert await task_records.autocontinue_started(fake_deps, "task-race", "task-c3") is False
    await task_records.release_autocontinue(fake_deps, "task-race")
    assert await task_records.autocontinue_started(fake_deps, "task-race", "task-c4") is True


async def test_stage_resume_seed_carries_state_and_requirements(
    fake_deps: Any, tmp_path: Path
) -> None:
    results_dir = tmp_path / "results"
    source_dir = results_dir / "task-src"
    (source_dir / "state").mkdir(parents=True)
    (source_dir / "state" / "progress.json").write_text('{"stages": []}', encoding="utf-8")
    (source_dir / "state" / "sources.jsonl").write_text('{"url": "https://a"}\n', encoding="utf-8")
    (source_dir / "state" / "workbook_spec.json").write_text("{}", encoding="utf-8")
    (source_dir / "report.md").write_text("notes", encoding="utf-8")

    await task_records.create_or_touch(fake_deps, "task-src", "12345", "The full original goal")
    report_bytes = (source_dir / "report.md").read_bytes()
    await task_records.mark_partial(
        fake_deps,
        "task-src",
        (
            {
                "path": str(source_dir / "report.md"),
                "size": len(report_bytes),
                "sha256": hashlib.sha256(report_bytes).hexdigest(),
                "verified": True,
            },
        ),
        "partial",
    )
    await task_records.record_task_state(
        fake_deps,
        "task-src",
        {
            "stages": [{"id": "research", "status": "done"}],
            "stages_done": ["research"],
            "stages_pending": ["artifacts"],
            "stage_signature": "sig-1",
            "sources_count": 1,
        },
    )
    snapshot = await task_records.snapshot(fake_deps, "task-src", "12345")
    assert snapshot is not None and snapshot.stage_signature == "sig-1"

    seed, inherited, _checkpoint = agent_tasks._stage_resume_seed(
        results_dir, "task-child", snapshot
    )

    assert (seed / "state" / "progress.json").is_file()
    assert (seed / "state" / "sources.jsonl").is_file()
    assert (seed / "state" / "workbook_spec.json").is_file()
    requirements = json.loads((seed / "state" / "requirements.json").read_text(encoding="utf-8"))
    assert requirements["original_request"] == "The full original goal"
    assert (seed / "report.md").is_file()
    assert inherited and inherited[0]["path"] == "/workspace/report.md"


async def test_long_clarification_requirement_is_preserved(fake_deps: Any) -> None:
    tail = "FINAL DELIVERABLE: multi-sheet formula workbook + sourced roadmap."
    long_intent = ("Background and context. " * 120) + tail
    assert len(long_intent) > 2336
    await clarifications.save_pending(
        fake_deps, "12345", long_intent, ("Which format?", "Which budget?")
    )
    loaded = await clarifications.load_pending(fake_deps, "12345")
    assert loaded is not None
    assert loaded.intent == long_intent.strip()
    assert loaded.intent.endswith(tail)

    long_answers = ("Answer detail. " * 220) + "END-ANSWER"
    assert len(long_answers) > 2000
    prompt = clarifications.compose_resumed_prompt(loaded.intent, loaded.questions, long_answers)
    assert tail in prompt
    assert long_answers in prompt
    assert "do not ask the same questions again" in prompt


def test_telegram_split_preserves_4096_char_clarification() -> None:
    base = "প্রশ্ন: বাজেট কত? Answer with options. " * 30
    message = (base * 10)[:4096]
    assert len(message) == 4096
    chunks = split_text(message)
    assert chunks == [message]
    longer = message + " additional requirement text that must not be silently dropped"
    parts = split_text(longer)
    assert all(len(part) <= 4096 for part in parts)
    assert "".join(parts) == longer


async def test_taskstatus_reports_stage_progress(fake_deps: Any, monkeypatch) -> None:
    from apps.worker import handlers

    snapshot = TaskSnapshot(
        task_id="task-demo",
        chat_id="12345",
        goal="research",
        status="failed",
        progress=("research checkpoint",),
        partial=True,
        artifacts=(),
        error="context",
        cancel_requested=False,
        stages_done=("requirements", "research"),
        stages_pending=("synthesis", "artifacts"),
        sources_count=4,
    )

    async def fake_status(_deps: Any, _chat: str, _slug: str) -> Any:
        return snapshot

    monkeypatch.setattr(handlers, "agent_task_status", fake_status)
    monkeypatch.setattr(handlers, "agent_task_enabled", lambda _deps: True)
    inbound = Message(conversation_id=uuid.uuid4(), direction="in", role="user")
    unified = UnifiedMessage(
        id="cmd:taskstatus",
        channel="telegram",
        channel_message_id="status-command",
        chat_id="12345",
        sender=Sender(channel_user_id="12345"),
        type="command",
        text="/taskstatus task-demo",
        command="taskstatus",
        command_args=["task-demo"],
        received_at=datetime.now(UTC),
    )
    reply = await handlers._handle_command(fake_deps, None, inbound, unified)
    assert "সম্পন্ন: requirements, research" in reply
    assert "বাকি: synthesis, artifacts" in reply
    assert "সংগৃহীত সূত্র: 4" in reply


# ── 4. representative complex task simulation with injected exhaustion ────

_SIM_PROMPT = (
    "USA-এর জন্য একটি Amazon Wholesale FBA গবেষণা ও বিনিয়োগ পরিকল্পনা তৈরি করো। "
    "চারটি যাচাইকৃত সূত্র ব্যবহার করে multi-sheet Excel workbook (formula-based) এবং "
    "একটি সংক্ষিপ্ত markdown research notes তৈরি করো।"
)

_FIXTURE_SOURCES = [
    {"url": "https://example.test/fees", "title": "Referral fees", "summary": "15% referral fee"},
    {"url": "https://example.test/fba", "title": "FBA costs", "summary": "fulfilment ~$3.5/unit"},
    {"url": "https://example.test/demand", "title": "Category demand", "summary": "Home 22% share"},
    {
        "url": "https://example.test/shipping",
        "title": "Freight",
        "summary": "$1.1/unit sea freight",
    },
]


class _StagedComplexWorker:
    """Deterministic stand-in for the sandbox worker + host runner pipeline.

    Attempt 1 (research stage): writes 3 of 4 source summaries to
    state/sources.jsonl and a partial research_notes.md, then "context
    exhausts" (exit 1 + context markers, manifest not ok).
    Attempt 2 (continuation from the seeded state/): finishes the 4th source,
    writes a multi-sheet workbook_spec.json and renders it with the real
    deterministic generator, then "context exhausts" again — the runner's
    post-session hook has already produced the workbook with zero LLM calls.
    """

    def __init__(self, task: Any, prompt: str) -> None:
        self.task = task
        self.prompt = prompt
        self.calls: list[dict[str, Any]] = []

    def _manifest(
        self,
        task_dir: Path,
        *,
        final_text: str,
        requests: int,
        tokens_in: int,
        tokens_out: int,
        summary: str,
    ) -> None:
        files = ra.scan_collected_files(task_dir)
        artifacts = [
            {
                "path": str((task_dir / entry["path"]).resolve()),
                "size": entry["size"],
                "sha256": entry["sha256"],
            }
            for entry in files
        ]
        validation_ok, checks = ra.validate_task(self.task, task_dir, parsed=None)
        payload = {
            "ok": False,  # session ended on the context wall; checks decide success
            "status": "failed",
            "summary": summary,
            "artifacts": artifacts,
            "spend": {"delta_requests": requests},
            "error": "hermes exited 1 (result frame 1)",
            "hermes": {
                "exit_code": 1,
                "requests_upper": requests,
                "tokens": {"input": tokens_in, "output": tokens_out},
                "final_text": final_text,
            },
            "validation": {
                "ok": validation_ok,
                "checks": [check.to_dict() for check in checks],
            },
            "state": ra.snap_state(task_dir),
            "files": files,
        }
        (task_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    def run(self, argv: list[str]) -> int:
        slug = argv[argv.index("--task-slug") + 1]
        results_dir = Path(argv[argv.index("--results-dir") + 1])
        seed_dir = Path(argv[argv.index("--seed-dir") + 1]) if "--seed-dir" in argv else None
        task_dir = results_dir / slug
        task_dir.mkdir(parents=True, exist_ok=True)
        attempt = len(self.calls) + 1
        self.calls.append({"attempt": attempt, "slug": slug, "seed": str(seed_dir)})
        state = task_dir / "state"
        state.mkdir(parents=True, exist_ok=True)
        if attempt == 1:
            (state / "requirements.json").write_text(
                json.dumps(
                    {"schema": "sahayak.task.requirements.v1", "original_request": self.prompt},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (state / "sources.jsonl").write_text(
                "".join(json.dumps(item) + "\n" for item in _FIXTURE_SOURCES[:3]),
                encoding="utf-8",
            )
            (state / "progress.json").write_text(
                json.dumps(
                    {
                        "stages": [
                            {"id": "requirements", "status": "done", "summary": "parsed"},
                            {"id": "research", "status": "in_progress", "summary": "3/4"},
                            {"id": "synthesis", "status": "pending", "summary": ""},
                            {"id": "artifacts", "status": "pending", "summary": ""},
                        ],
                        "remaining": ["collect source 4", "write workbook_spec.json"],
                    }
                ),
                encoding="utf-8",
            )
            (task_dir / "research_notes.md").write_text(
                "# Research notes (partial)\n\n3 of 4 sources collected.\n", encoding="utf-8"
            )
            self._manifest(
                task_dir,
                final_text=(
                    "This conversation has grown too large to send ... "
                    "Session auto-reset after the context window filled."
                ),
                requests=11,
                tokens_in=480_000,
                tokens_out=9_000,
                summary="আংশিক গবেষণা নোট তৈরি হয়েছে; workbook বাকি।",
            )
            return 1
        # Continuation attempt: must start from the seeded working memory.
        assert seed_dir is not None
        seeded_state = seed_dir / "state"
        assert (seeded_state / "progress.json").is_file(), "state/progress.json must be seeded"
        assert (seeded_state / "sources.jsonl").is_file(), "sources must be seeded"
        assert (seed_dir / "research_notes.md").is_file(), "inherited artifact must be seeded"
        assert len((seeded_state / "sources.jsonl").read_text(encoding="utf-8").splitlines()) == 3
        shutil.copy2(seeded_state / "sources.jsonl", state / "sources.jsonl")
        with (state / "sources.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_FIXTURE_SOURCES[3]) + "\n")
        shutil.copy2(seed_dir / "research_notes.md", task_dir / "research_notes.md")
        (state / "workbook_spec.json").write_text(json.dumps(_WORKBOOK_SPEC), encoding="utf-8")
        (state / "progress.json").write_text(
            json.dumps(
                {
                    "stages": [
                        {"id": "requirements", "status": "done", "summary": "parsed"},
                        {"id": "research", "status": "done", "summary": "4/4 sources"},
                        {"id": "synthesis", "status": "done", "summary": "spec written"},
                        {"id": "artifacts", "status": "in_progress", "summary": "rendering"},
                    ],
                    "remaining": ["verify workbook"],
                }
            ),
            encoding="utf-8",
        )
        # The runner's deterministic post-session hook renders the workbook from
        # the saved spec — zero additional LLM calls.
        rendered = subprocess.run(
            [sys.executable, str(GEN_PATH), str(state / "workbook_spec.json")],
            cwd=str(task_dir),
            capture_output=True,
            text=True,
        )
        assert rendered.returncode == 0, rendered.stdout + rendered.stderr
        (state / "workbook_result.json").write_text(
            rendered.stdout.strip().splitlines()[-1], encoding="utf-8"
        )
        self._manifest(
            task_dir,
            final_text=("This conversation has grown too large ... Session auto-reset."),
            requests=4,
            tokens_in=90_000,
            tokens_out=3_000,
            summary="Workbook তৈরি ও যাচাই হয়েছে।",
        )
        return 1


async def test_complex_research_task_recovers_from_injected_context_exhaustion(
    fake_deps: Any, monkeypatch, tmp_path: Path, capsys
) -> None:
    # File-backed SQLite: concurrent sessions get separate connections, exactly
    # like the production WAL database (the in-memory test DB shares one).
    from core.config import Settings
    from core.db.session import build_session_factory, create_all
    from core.deps import Deps

    _, _, results_dir = _configure(monkeypatch, tmp_path)
    sim_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'sim.db'}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token="test-token",
        telegram_webhook_secret="test-secret",
        owner_telegram_id=OWNER_ID,
        owner_name="টেস্ট",
        _env_file=None,
    )
    sim_factory = build_session_factory(sim_settings.database_url)
    await create_all(sim_factory)
    sim_deps = Deps(sim_settings)
    sim_deps.queue = SpyingQueue()
    fake_deps = sim_deps
    task = _custom_task(_SIM_PROMPT)
    worker = _StagedComplexWorker(task, _SIM_PROMPT)

    async def fake_exec(launcher: str, *args: str, **kwargs: Any) -> FakeProcess:
        returncode = worker.run([launcher, *args])
        return FakeProcess(returncode=returncode)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("SAHAYAK_TASK_MAX_CONTINUATIONS", "1")

    started = time.monotonic()
    await agent_tasks.run_agent_task(fake_deps, OWNER_ID, _SIM_PROMPT)
    for _ in range(200):
        pending = [item for item in list(agent_tasks._BACKGROUND_TASKS) if not item.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.sleep(0)
    elapsed = time.monotonic() - started

    # Two attempts total (initial + one bounded continuation), never a third.
    assert [call["attempt"] for call in worker.calls] == [1, 2]
    first_slug = worker.calls[0]["slug"]
    second_slug = worker.calls[1]["slug"]
    assert first_slug != second_slug

    first = await task_records.snapshot(fake_deps, first_slug, OWNER_ID)
    second = await task_records.snapshot(fake_deps, second_slug, OWNER_ID)
    assert first is not None and second is not None
    assert first.status == "failed" and first.partial is True
    assert [Path(item["path"]).name for item in first.artifacts] == ["research_notes.md"]
    assert second.status == "succeeded" and second.partial is False
    # Only the newly produced workbook is delivered from the continuation.
    assert [Path(item["path"]).name for item in second.artifacts] == ["research_plan.xlsx"]
    assert second.continuation_depth == 1
    assert second.stages_done == ("requirements", "research", "synthesis")
    assert second.sources_count == 4

    payloads = await _outbox_payloads(fake_deps)
    documents = [Path(item["path"]).name for item in payloads if item.get("type") == "document"]
    assert documents == ["research_notes.md", "research_plan.xlsx"], "no duplicate attachments"
    texts = [item["text"] for item in payloads if item.get("type", "text") == "text"]
    acks = [
        text for text in texts if agent_tasks.TASK_ACK in text or agent_tasks.RESUME_ACK in text
    ]
    assert len(acks) == 2, "one acknowledgement per attempt"
    resume_ack = next(text for text in acks if agent_tasks.RESUME_ACK in text)
    assert "সম্পন্ন ধাপ: requirements" in resume_ack
    assert "বাকি ধাপ: research, synthesis, artifacts" in resume_ack
    assert all("কাজটি এখনো চলছে" not in text for text in texts), "no timer spam"
    assert any("কনটেক্সট সীমা" in text for text in texts), "honest context-reset note"

    # The workbook is a real multi-sheet formula workbook.
    workbook_path = results_dir / second_slug / "research_plan.xlsx"
    from openpyxl import load_workbook

    book = load_workbook(workbook_path)
    assert book.sheetnames == ["Inputs", "Scenarios", "Summary", "Sources", "Assumptions"]
    assert book["Inputs"]["B5"].value == "=SUM(B2:B4)"
    assert book["Summary"]["B3"].value == "=Scenarios!D5"
    book.close()

    # The deterministic generator result stays internal (never an artifact).
    manifest = json.loads((results_dir / second_slug / "manifest.json").read_text("utf-8"))
    check_names = {check["name"]: check for check in manifest["validation"]["checks"]}
    assert check_names["custom:research_plan.xlsx:formulas"]["ok"] is True
    assert manifest["state"]["stages_done"] == ["requirements", "research", "synthesis"]
    assert manifest["state"]["workbook_result"]["status"] == "generated"
    state_docs = [name for name in documents if name.endswith((".json", ".jsonl"))]
    assert state_docs == []

    summary = {
        "wall_seconds": round(elapsed, 3),
        "attempts": len(worker.calls),
        "requests_total": 11 + 4,
        "tokens_input_total": 480_000 + 90_000,
        "tokens_output_total": 9_000 + 3_000,
        "generator_llm_calls": 0,
        "deliverables": documents,
        "outbox_payloads": len(payloads),
        "continuation_depth": second.continuation_depth,
        "checkpoint_carried": True,
        "artifact_correct": True,
    }
    print("SIMULATION_SUMMARY=" + json.dumps(summary))
    output = capsys.readouterr().out
    assert "SIMULATION_SUMMARY=" in output
    # Evidence capture for the release report (opt-in, never in CI runs).
    out_path = os.environ.get("SAHAYAK_SIM_SUMMARY_OUT", "").strip()
    if out_path:
        await asyncio.to_thread(
            Path(out_path).write_text, json.dumps(summary, indent=2), encoding="utf-8"
        )
