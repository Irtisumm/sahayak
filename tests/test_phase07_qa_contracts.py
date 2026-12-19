"""Independent Phase 7A QA contract tests (offline, in-memory DB, no Railway).

These tests exercise the actual delivery, task-record and interface contracts
without a network call, production access or subprocess execution.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from apps import agent_tasks, task_records
from core.db.models import Outbox, Task
from tests.conftest import SpyingQueue

_REPO = Path(__file__).resolve().parents[1]
_INTERFACES = _REPO / "docs" / "phase07" / "INTERFACES.md"
_SYNTHETIC_PROVIDER_KEY = "sk-QAabcdefghijklmnopqrstuvwxyz0123456789"
_SYNTHETIC_GITHUB_KEY = "ghp_" + "A" * 36


class _FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.pid = 54321
        self.returncode = returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""

    async def wait(self) -> int:
        return int(self.returncode or 0)

    def kill(self) -> None:
        self.returncode = -9


def _configure_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, Path, Path]:
    runner = tmp_path / "runner" / "run_acceptance.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("# mocked runner; never executed\n", encoding="utf-8")
    token_file = tmp_path / "bridge.token"
    token_file.write_text("synthetic-token-placeholder", encoding="utf-8")
    results_dir = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results_dir))
    monkeypatch.delenv("SAHAYAK_TASK_LEDGER", raising=False)
    monkeypatch.setenv("SAHAYAK_TASK_NETWORK", "bridge")
    monkeypatch.delenv("SAHAYAK_TASK_BRIDGE_URL", raising=False)
    monkeypatch.delenv("SAHAYAK_TASK_RESEARCH_PROXY", raising=False)
    monkeypatch.delenv("SAHAYAK_TASK_SKILLS_DIR", raising=False)
    monkeypatch.delenv("SAHAYAK_BEACON_ENABLED", raising=False)
    return runner, token_file, results_dir


def _install_fake_runner(monkeypatch: pytest.MonkeyPatch, *, returncode: int) -> None:
    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(returncode)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)


def _write_manifest(
    results_dir: Path,
    slug: str,
    artifacts: list[Path],
    *,
    summary: str,
    ok: bool,
    status: str | None = None,
    partial: bool = False,
    partial_reason: str | None = None,
) -> Path:
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True)
    payload: dict[str, Any] = {
        "ok": ok,
        "summary": summary,
        "artifacts": [
            {
                "path": str(path.resolve()),
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in artifacts
        ],
        "spend": {"requests": 1},
        "partial": partial,
    }
    if status is not None:
        payload["status"] = status
    if partial_reason is not None:
        payload["partial_reason"] = partial_reason
    manifest = task_dir / "manifest.json"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    return manifest


async def _outbox_payloads(deps) -> list[dict[str, Any]]:
    async with deps.session_factory() as session:
        rows = (
            (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
        )
        return [dict(row.payload or {}) for row in rows]


async def test_failed_task_with_verified_report_delivered_as_partial_not_complete(
    fake_deps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure_runner(monkeypatch, tmp_path)
    prompt = "Prepare a research report on German universities"
    slug = agent_tasks._task_slug("12345", prompt)
    report = tmp_path / "verified_report.md"
    report.write_text(
        "# Partial findings\n\nVerified source: https://www.daad.de/en/\n",
        encoding="utf-8",
    )
    empty = tmp_path / "blocked.html"
    empty.write_bytes(b"")
    _write_manifest(
        results_dir,
        slug,
        [report, empty],
        summary="The report is complete and all sources are verified.",  # untrusted
        ok=False,
        status="partial",
        partial=True,
        partial_reason="2 of 5 sources verified before the worker stopped",
    )
    _install_fake_runner(monkeypatch, returncode=1)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    payloads = await _outbox_payloads(fake_deps)
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    text_payloads = [p for p in payloads[1:] if p.get("type", "text") == "text"]
    assert len(text_payloads) == 1
    summary = text_payloads[0]["text"]
    assert summary.startswith(agent_tasks._PARTIAL_REPLY)
    assert summary != agent_tasks._FAILURE_REPLY
    assert "report is complete" not in summary.casefold()

    documents = [p for p in payloads if p.get("type") == "document"]
    assert [Path(p["path"]).name for p in documents] == ["verified_report.md"]
    assert "অসম্পূর্ণ" in documents[0]["caption"]
    assert all("আপনার তৈরি ফাইল" not in p.get("caption", "") for p in documents)

    snapshot = await task_records.snapshot(fake_deps, slug, "12345")
    assert snapshot is not None
    assert snapshot.status == "failed"
    assert snapshot.status != "succeeded"
    assert snapshot.partial is True
    assert [Path(a["path"]).name for a in snapshot.artifacts] == ["verified_report.md"]

    async with fake_deps.session_factory() as session:
        row = await session.get(Task, slug)
    assert row is not None
    assert row.status == "failed"
    assert row.result["partial"] is True
    assert isinstance(row.result["partial_reason"], str)
    assert row.result["partial_reason"].strip()


async def test_failed_task_with_only_empty_or_unrelated_html_stays_failure(
    fake_deps, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure_runner(monkeypatch, tmp_path)
    prompt = "Prepare a research report on German universities"
    slug = agent_tasks._task_slug("12345", prompt)
    empty = tmp_path / "empty.html"
    empty.write_bytes(b"")
    unrelated = tmp_path / "unrelated.html"
    unrelated.write_text(
        "<html><body>Totally unrelated page</body></html>", encoding="utf-8"
    )
    _write_manifest(
        results_dir,
        slug,
        [empty, unrelated],
        summary="I created the requested report.",
        ok=False,
        status="failed",
        partial=False,
    )
    _install_fake_runner(monkeypatch, returncode=1)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    payloads = await _outbox_payloads(fake_deps)
    assert [p.get("type", "text") for p in payloads] == ["text", "text"]
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert payloads[1]["text"] == agent_tasks._FAILURE_REPLY
    assert all(p.get("type") != "document" for p in payloads)

    snapshot = await task_records.snapshot(fake_deps, slug, "12345")
    assert snapshot is not None
    assert snapshot.status == "failed"
    assert snapshot.partial is False
    assert snapshot.artifacts == ()


async def test_task_record_partial_status_is_explicit_and_owner_scoped(
    fake_deps, tmp_path: Path
) -> None:
    report = tmp_path / "partial.md"
    report.write_text("# partial\n", encoding="utf-8")
    task_id = "task-qa-partial"
    await task_records.create_or_touch(fake_deps, task_id, "12345", "research a topic")
    await task_records.mark_partial(
        fake_deps,
        task_id,
        [
            {
                "path": str(report),
                "size": report.stat().st_size,
                "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
            }
        ],
        "worker stopped after 2 of 5 sources",
    )

    owner_view = await task_records.snapshot(fake_deps, task_id, "12345")
    assert owner_view is not None
    assert owner_view.status == "failed"
    assert owner_view.partial is True
    assert owner_view.artifacts[0]["verified"] is True
    assert Path(owner_view.artifacts[0]["path"]).name == "partial.md"

    # Another owner can neither read nor cancel the task.
    assert await task_records.snapshot(fake_deps, task_id, "99999") is None
    assert await task_records.request_cancel(fake_deps, task_id, "99999") is False

    async with fake_deps.session_factory() as session:
        row = await session.get(Task, task_id)
    assert row is not None
    assert row.reply_chat_id == "12345"
    assert row.status == "failed"
    assert row.result["schema"] == task_records.TASK_SCHEMA
    assert row.result["partial"] is True
    assert row.result["partial_reason"] == "worker stopped after 2 of 5 sources"


@pytest.mark.parametrize("failed_partial", [False, True])
async def test_no_secret_shaped_value_is_delivered_in_caption_or_artifact_path(
    fake_deps,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed_partial: bool,
) -> None:
    _, _, results_dir = _configure_runner(monkeypatch, tmp_path)
    prompt = "Prepare a research report on German universities"
    slug = agent_tasks._task_slug("12345", prompt)
    safe = tmp_path / "safe_report.md"
    safe.write_text("# Safe report\n", encoding="utf-8")
    secret_dir = tmp_path / _SYNTHETIC_PROVIDER_KEY
    secret_dir.mkdir()
    secret_in_path = secret_dir / "report.md"
    secret_in_path.write_text("# Report\n", encoding="utf-8")
    secret_in_name = tmp_path / f"{_SYNTHETIC_GITHUB_KEY}.pdf"
    secret_in_name.write_bytes(b"%PDF-1.4\n")

    artifacts = [safe, secret_in_path, secret_in_name]
    if failed_partial:
        _write_manifest(
            results_dir,
            slug,
            artifacts,
            summary="partial",
            ok=False,
            status="partial",
            partial=True,
        )
        returncode = 1
    else:
        _write_manifest(results_dir, slug, artifacts, summary="done", ok=True)
        returncode = 0
    _install_fake_runner(monkeypatch, returncode=returncode)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    payloads = await _outbox_payloads(fake_deps)
    serialized_payloads = [
        (payload, json.dumps(payload, ensure_ascii=False)) for payload in payloads
    ]
    for token in (_SYNTHETIC_PROVIDER_KEY, _SYNTHETIC_GITHUB_KEY):
        for payload, serialized in serialized_payloads:
            assert token not in serialized, (
                "secret-shaped value delivered in caption/artifact path: "
                f"{payload.get('caption') or payload.get('path')}"
            )


def test_interfaces_requires_explicit_railway_project_environment_service_target() -> None:
    text = _INTERFACES.read_text(encoding="utf-8")
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    railway_paragraphs = [p for p in paragraphs if "railway" in p.casefold()]
    assert railway_paragraphs, (
        "docs/phase07/INTERFACES.md has no deployment-target contract requiring "
        "explicit Railway project/environment/service targeting"
    )
    contract = " ".join(
        " ".join(paragraph.casefold().split()) for paragraph in railway_paragraphs
    )
    for required in ("explicit", "project", "environment", "service"):
        assert required in contract, (
            "Railway deployment-target contract must require explicit "
            "project/environment/service targeting"
        )
