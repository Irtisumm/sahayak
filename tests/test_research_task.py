"""Integration tests for /research task delivery (offline, fake pipeline)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlalchemy import select

from apps import research_task, task_records
from core.db.models import Outbox, Task
from tests.conftest import SpyingQueue


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    runner = tmp_path / "runner" / "run_acceptance.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("# fake\n", encoding="utf-8")
    token = tmp_path / "bridge.token"
    token.write_text("synthetic-token", encoding="utf-8")
    results = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results))
    monkeypatch.delenv("SAHAYAK_TASK_LEDGER", raising=False)
    return results


def test_parse_research_command() -> None:
    topic, urls = research_task.parse_research_command(
        "/research Germany tuition | https://a.example/x https://b.example/y"
    )
    assert topic == "Germany tuition"
    assert urls == ["https://a.example/x", "https://b.example/y"]
    assert research_task.parse_research_command("/research no urls")[1] == []


async def _outbox_payloads(deps) -> list[dict[str, object]]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
        return [dict(row.payload or {}) for row in rows]


async def test_research_task_delivers_report_and_source_count(
    fake_deps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results = _configure(monkeypatch, tmp_path)
    slug = "research-test"

    def fake_pipeline(topic, task_dir, **kwargs):
        path = Path(task_dir) / "research_report.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# initial\n", encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return {
            "status": "completed",
            "partial": False,
            "verified_source_count": 3,
            "gaps": ["coverage limited to fetched pages"],
            "artifact": {
                "path": str(path),
                "filename": path.name,
                "size": path.stat().st_size,
                "sha256": digest,
                "partial": False,
                "verified_source_count": 3,
            },
        }

    async def fake_synth(deps, task_dir, topic):
        return "# Final report\n\nSource: https://a.example/x\n", None

    monkeypatch.setattr(research_task, "run_research_pipeline", fake_pipeline)
    monkeypatch.setattr(research_task, "_synthesize", fake_synth)
    fake_deps.queue = SpyingQueue()
    await research_task._run_research(
        fake_deps, "12345", "Germany tuition", ["https://a.example/x", "https://b.example/y"], slug
    )

    payloads = await _outbox_payloads(fake_deps)
    assert [p.get("type", "text") for p in payloads] == ["text", "text", "document"]
    assert str(payloads[0]["text"]) == research_task.RESEARCH_ACK
    assert "যাচাইকৃত সূত্র: 3" in str(payloads[1]["text"])
    assert Path(str(payloads[2]["path"])).name == "research_report.md"
    assert (results / slug / "research_report.md").read_text(encoding="utf-8").startswith("# Final")
    snapshot = await task_records.snapshot(fake_deps, slug, "12345")
    assert snapshot is not None and snapshot.status == "succeeded"


async def test_research_task_partial_is_explicit(
    fake_deps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    slug = "research-partial"

    def fake_pipeline(topic, task_dir, **kwargs):
        path = Path(task_dir) / "research_report.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Partial\n", encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return {
            "status": "partial",
            "partial": True,
            "verified_source_count": 1,
            "gaps": ["only one source verified"],
            "artifact": {
                "path": str(path),
                "filename": path.name,
                "size": path.stat().st_size,
                "sha256": digest,
                "partial": True,
                "verified_source_count": 1,
            },
        }

    monkeypatch.setattr(research_task, "run_research_pipeline", fake_pipeline)
    fake_deps.queue = SpyingQueue()
    await research_task._run_research(
        fake_deps, "12345", "Topic", ["https://a.example/x", "https://b.example/y"], slug
    )
    payloads = await _outbox_payloads(fake_deps)
    assert "অসম্পূর্ণ" in str(payloads[1]["text"])
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, slug)
    assert row is not None and row.status == "failed"
    assert row.result["partial"] is True
