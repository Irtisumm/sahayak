"""Independent Phase 7A contract tests (offline, no live workflows).

These tests exercise the actual Phase 7A contracts in ``apps/`` without
launching a Hermes worker, a browser, a web search, Railway, or any network
request. They verify state separation, owner scoping, immutability, rejection
boundaries and honest anti-claims; they are not a substitute for the live
Stage A acceptance evidence recorded in ``docs/phase07/REAL_ACCEPTANCE.md``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from apps import (
    agent_tasks,
    browser_contract,
    capability_context,
    project_workspace,
    research_evidence,
    task_records,
    task_recovery,
)
from apps.agent_tasks import ManifestArtifact
from apps.task_records import TaskSnapshot
from core.db.models import Outbox, Task
from tests.conftest import SpyingQueue

_PROVIDER_KEY = "sk-QAabcdefghijklmnopqrstuvwxyz0123456789"
_GITHUB_KEY = "ghp_" + "B" * 36
_FALLBACK_SUMMARY = "কাজটি সম্পন্ন হয়েছে।"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest_artifact(path: Path) -> ManifestArtifact:
    return ManifestArtifact(
        path=path.resolve(),
        size=path.stat().st_size,
        sha256=_digest(path),
    )


async def _age_task(deps, task_id: str, seconds: int) -> None:
    async with deps.session_factory() as session:
        row = await session.get(Task, task_id)
        assert row is not None
        row.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds)
        await session.commit()


async def test_complete_and_partial_tasks_are_distinguishable_and_owner_scoped(
    fake_deps, tmp_path: Path
) -> None:
    complete_file = tmp_path / "complete.md"
    complete_file.write_text("# Complete deliverable\n", encoding="utf-8")
    partial_file = tmp_path / "partial.md"
    partial_file.write_text("# Partial findings\n", encoding="utf-8")

    await task_records.create_or_touch(fake_deps, "task-qa-complete", "12345", "complete goal")
    await task_records.append_progress(fake_deps, "task-qa-complete", "finished")
    await task_records.mark_succeeded(
        fake_deps,
        "task-qa-complete",
        "completed summary",
        [
            {
                "path": str(complete_file),
                "size": complete_file.stat().st_size,
                "sha256": _digest(complete_file),
            }
        ],
    )

    await task_records.create_or_touch(fake_deps, "task-qa-partial", "12345", "partial goal")
    await task_records.append_progress(fake_deps, "task-qa-partial", "2 of 5 sources verified")
    await task_records.mark_partial(
        fake_deps,
        "task-qa-partial",
        [
            {
                "path": str(partial_file),
                "size": partial_file.stat().st_size,
                "sha256": _digest(partial_file),
            }
        ],
        "worker stopped after 2 of 5 sources",
    )

    complete = await task_records.snapshot(fake_deps, "task-qa-complete", "12345")
    partial = await task_records.snapshot(fake_deps, "task-qa-partial", "12345")
    assert complete is not None and partial is not None
    assert complete.status == "succeeded"
    assert complete.partial is False
    assert partial.status == "failed"
    assert partial.partial is True
    assert partial.status != complete.status
    assert partial.status != "succeeded"
    assert [Path(a["path"]).name for a in complete.artifacts] == ["complete.md"]
    assert [Path(a["path"]).name for a in partial.artifacts] == ["partial.md"]
    assert complete.artifacts[0]["verified"] is True
    assert partial.artifacts[0]["verified"] is True
    assert partial.progress == ("2 of 5 sources verified",)

    # Another owner can neither read nor control either task.
    assert await task_records.snapshot(fake_deps, "task-qa-complete", "99999") is None
    assert await task_records.snapshot(fake_deps, "task-qa-partial", "99999") is None
    assert await task_records.request_cancel(fake_deps, "task-qa-complete", "99999") is False
    assert await task_records.request_cancel(fake_deps, "task-qa-partial", "99999") is False

    async with fake_deps.session_factory() as session:
        complete_row = await session.get(Task, "task-qa-complete")
        partial_row = await session.get(Task, "task-qa-partial")
    assert complete_row is not None and partial_row is not None
    assert complete_row.reply_chat_id == "12345"
    assert partial_row.reply_chat_id == "12345"
    assert complete_row.result["schema"] == task_records.TASK_SCHEMA
    assert partial_row.result["schema"] == task_records.TASK_SCHEMA
    assert complete_row.result["partial"] is False
    assert partial_row.result["partial"] is True
    assert partial_row.result["partial_reason"] == "worker stopped after 2 of 5 sources"
    assert complete_row.status == "succeeded"
    assert partial_row.status == "failed"


async def test_interrupted_task_is_not_successful_and_resume_prompt_excludes_unverified_artifacts(
    fake_deps, tmp_path: Path
) -> None:
    verified_file = tmp_path / "verified.md"
    verified_file.write_text("# Verified findings\n", encoding="utf-8")
    unverified_file = tmp_path / "scratch.html"
    unverified_file.write_text("<html><body>unverified page</body></html>", encoding="utf-8")

    task_id = "task-qa-interrupted"
    await task_records.create_or_touch(fake_deps, task_id, "12345", "finish the research report")
    await task_records.append_progress(fake_deps, task_id, "two sources verified")
    await task_records.set_checkpoint(fake_deps, task_id, verified_file)
    await task_records.mark_partial(
        fake_deps,
        task_id,
        [
            {
                "path": str(verified_file),
                "size": verified_file.stat().st_size,
                "sha256": _digest(verified_file),
                "verified": True,
            },
            {
                "path": str(unverified_file),
                "size": unverified_file.stat().st_size,
                "sha256": _digest(unverified_file),
                "verified": False,
            },
        ],
        "worker exited before completion",
    )
    # Simulate a worker that died while the task was still marked running.
    async with fake_deps.session_factory() as session:
        row = await session.get(Task, task_id)
        assert row is not None
        row.status = "running"
        row.finished_at = None
        row.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=600)
        await session.commit()

    # Another owner's stale running task must never appear in this owner's scan.
    await task_records.create_or_touch(fake_deps, "task-qa-foreign", "99999", "foreign task")
    await _age_task(fake_deps, "task-qa-foreign", 600)

    found = await task_recovery.find_interrupted(fake_deps, older_than_seconds=120)
    assert [snap.task_id for snap in found] == [task_id]
    snap = found[0]
    assert snap.status == "running"
    assert snap.status != "succeeded"
    assert snap.partial is True
    assert [Path(a["path"]).name for a in snap.artifacts] == [
        "verified.md",
        "scratch.html",
    ]

    decision = task_recovery.decide_recovery(snap)
    assert decision.action == "resume"
    prompt = task_recovery.build_resume_prompt(snap)
    assert "finish the research report" in prompt
    assert str(verified_file) in prompt
    assert str(unverified_file) not in prompt
    assert "scratch.html" not in prompt
    assert "do not repeat" in prompt.casefold()

    # Unverified artifacts (explicit False or missing verified flag) are excluded.
    manual = TaskSnapshot(
        task_id="manual",
        chat_id="12345",
        goal="manual goal",
        status="running",
        progress=(),
        partial=False,
        artifacts=(
            {"path": "/work/good.md", "size": 10, "sha256": "a" * 64, "verified": True},
            {"path": "/work/bad.md", "size": 10, "sha256": "b" * 64, "verified": False},
            {"path": "/work/missing-flag.md", "size": 10, "sha256": "c" * 64},
        ),
        error=None,
        cancel_requested=False,
    )
    manual_prompt = task_recovery.build_resume_prompt(manual)
    assert "/work/good.md" in manual_prompt
    assert "/work/bad.md" not in manual_prompt
    assert "/work/missing-flag.md" not in manual_prompt

    # Foreign task is not marked interrupted by this owner.
    assert await task_recovery.mark_interrupted(fake_deps, "task-qa-foreign") is False
    assert await task_recovery.mark_interrupted(fake_deps, task_id) is True

    async with fake_deps.session_factory() as session:
        row = await session.get(Task, task_id)
        foreign_row = await session.get(Task, "task-qa-foreign")
    assert row is not None and foreign_row is not None
    assert row.status == "failed"
    assert row.status != "succeeded"
    assert row.error["code"] == "interrupted"
    assert "interrupted" in row.error["detail"]
    assert row.result["interrupted"] is True
    assert row.result["partial"] is True
    assert row.finished_at is not None
    assert foreign_row.status == "running"
    assert await task_recovery.mark_interrupted(fake_deps, task_id) is False

    cancelled = TaskSnapshot(
        task_id="cancelled",
        chat_id="12345",
        goal="goal",
        status="running",
        progress=("step",),
        partial=False,
        artifacts=(),
        error=None,
        cancel_requested=True,
    )
    assert task_recovery.decide_recovery(cancelled).action == "fail"


def test_project_versions_are_immutable_and_followup_creates_version_two(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    created = project_workspace.create_project("owner-qa", "QA Landing Page", root=root)
    project_id = created["project_id"]
    project_path = project_workspace.project_dir("owner-qa", project_id, root=root)
    assert Path(created["path"]) == project_path
    assert project_path.is_relative_to(root.resolve())

    src1 = tmp_path / "src-v1"
    (src1 / "assets").mkdir(parents=True)
    (src1 / "index.html").write_text("<h1>Version one</h1>", encoding="utf-8")
    (src1 / "assets" / "app.js").write_text("console.log('v1');\n", encoding="utf-8")
    v1 = project_workspace.commit_version(
        "owner-qa", project_id, src1, root=root, message="initial version"
    )
    assert v1["sequence"] == 1
    assert v1["version"] == 1
    v1_dir = project_path / "versions" / "1"
    v1_index = (v1_dir / "index.html").read_text(encoding="utf-8")
    assert v1_index == "<h1>Version one</h1>"
    assert (v1_dir / "assets" / "app.js").read_text(encoding="utf-8") == "console.log('v1');\n"

    # Mutating the source tree after commit must not change the immutable snapshot.
    (src1 / "index.html").write_text("<h1>mutated source</h1>", encoding="utf-8")
    assert (v1_dir / "index.html").read_text(encoding="utf-8") == v1_index

    loaded = project_workspace.load_project("owner-qa", project_id, root=root)
    assert loaded["current_version"] == 1
    assert (project_path / "current").read_text(encoding="utf-8").strip() == "1"
    followup = project_workspace.build_followup_prompt(
        loaded, "Make the heading responsive and add a footer."
    )
    assert "Current committed version: 1" in followup
    assert "make the heading responsive and add a footer." in followup.casefold()
    assert "edit the existing files in place" in followup
    assert "do not create a new project" in followup
    assert str(project_path) in followup

    src2 = tmp_path / "src-v2"
    src2.mkdir(parents=True)
    (src2 / "index.html").write_text("<h1>Version two</h1>", encoding="utf-8")
    (src2 / "footer.js").write_text("document.body.append('footer');", encoding="utf-8")
    v2 = project_workspace.commit_version(
        "owner-qa", project_id, src2, root=root, message="follow-up edit"
    )
    assert v2["sequence"] == 2
    assert v2["version"] == 2
    assert v2["files"] == 2

    # Version 1 is preserved byte-for-byte; version 2 is the new current state.
    assert (v1_dir / "index.html").read_text(encoding="utf-8") == v1_index
    assert not (v1_dir / "footer.js").exists()
    v2_dir = project_path / "versions" / "2"
    assert (v2_dir / "index.html").read_text(encoding="utf-8") == "<h1>Version two</h1>"
    assert (v2_dir / "footer.js").read_text(encoding="utf-8") == "document.body.append('footer');"
    assert (project_path / "current").read_text(encoding="utf-8").strip() == "2"
    assert [
        entry["sequence"]
        for entry in project_workspace.list_versions("owner-qa", project_id, root=root)
    ] == [1, 2]
    loaded2 = project_workspace.load_project("owner-qa", project_id, root=root)
    assert loaded2["current_version"] == 2
    assert Path(loaded2["current_path"]) == v2_dir
    assert "Current committed version: 2" in project_workspace.build_followup_prompt(
        loaded2, "Change the footer colour."
    )

    # Attempting to overwrite version 1 is rejected and leaves it untouched.
    with pytest.raises(project_workspace.VersionExistsError):
        project_workspace.commit_version("owner-qa", project_id, src2, root=root, sequence=1)
    assert (v1_dir / "index.html").read_text(encoding="utf-8") == v1_index
    assert not (v1_dir / "footer.js").exists()

    # Projects are owner-scoped on disk.
    with pytest.raises(project_workspace.ProjectNotFoundError):
        project_workspace.load_project("other-owner", project_id, root=root)


def test_research_evidence_rejects_empty_wrong_and_private_sources_and_keeps_full_urls(
    tmp_path: Path,
) -> None:
    topic = "Germany master's applications"
    good_url = "https://www.daad.de/en/study-in-germany/applications/?lang=en#deadlines"
    good_title = "Master's programmes in Germany - DAAD"
    good_text = (
        "Applications for international students to master's programmes in Germany "
        "are submitted directly to each university. Check deadlines before applying."
    )

    good = research_evidence.assess_source(good_url, good_title, good_text, topic)
    assert good.status == "verified"
    assert good.url == good_url
    assert good.content_sha256 != research_evidence.EMPTY_SHA256
    assert good.excerpt

    empty = research_evidence.assess_source(good_url, good_title, "", topic)
    assert empty.status == "empty"
    assert empty.excerpt == ""
    assert empty.content_sha256 == research_evidence.EMPTY_SHA256
    assert research_evidence.assess_source(good_url, good_title, "  \n\t ", topic).status == (
        "empty"
    )

    wrong = research_evidence.assess_source(
        "https://example.org/gardening",
        "Tomato gardening tips",
        "Water your tomato plants daily and add compost in spring.",
        topic,
    )
    assert wrong.status == "irrelevant"

    blocked = research_evidence.assess_source(
        "https://example.org/portal",
        "Example Portal",
        "Please log in to continue to your account.",
        topic,
    )
    assert blocked.status == "blocked"

    private_and_non_http = (
        "file:///etc/passwd",
        "data:text/html,<h1>x</h1>",
        "javascript:alert(1)",
        "/relative/path",
        "https://user:pass@example.com/",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://192.168.1.20/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
    )
    for bad_url in private_and_non_http:
        with pytest.raises(ValueError):
            research_evidence.validate_source_url(bad_url)
    with pytest.raises(ValueError):
        research_evidence.assess_source("http://127.0.0.1/secret", good_title, good_text, topic)
    with pytest.raises(ValueError):
        research_evidence.SourceEvidence(
            url="file:///tmp/x.html",
            title="x",
            accessed_at="2026-12-19T00:00:00Z",
            status="verified",
            content_sha256="a" * 64,
            excerpt="x",
            claims=(),
        )

    # A full absolute http(s) URL is required; a bare hostname is rejected.
    with pytest.raises(ValueError):
        research_evidence.validate_source_url("www.daad.de/en/study-in-germany/")

    task_dir = tmp_path / "research-task"
    for evidence in (good, empty, wrong, blocked):
        research_evidence.append_evidence_jsonl(task_dir, evidence)
    loaded = research_evidence.load_verified_sources(task_dir)
    assert loaded == [good]
    rendered = research_evidence.render_source_list(loaded)
    assert f"accessed {good.accessed_at[:10]}" in rendered
    assert rendered.count("http") == 1
    assert good_url in rendered
    assert "example.org" not in rendered
    assert research_evidence.render_source_list([empty, wrong, blocked]) == ""

    honest = research_evidence.render_source_list([empty, wrong, blocked], require_verified=False)
    for marker in ("empty", "irrelevant", "blocked"):
        assert f"[{marker} - not used as a source]" in honest


def test_browser_actions_require_approval_and_runtime_reports_no_driver() -> None:
    assert browser_contract.BROWSER_DRIVER_AVAILABLE is False
    assert browser_contract.requires_approval(browser_contract.BrowserAction.SUBMIT) is True
    for external in (
        "submit",
        "account_creation",
        "publication",
        "purchase",
        "send_message",
        "external_effect",
    ):
        assert browser_contract.requires_approval(external) is True
    for read_only in ("navigate", "snapshot", "extract", "fill"):
        assert browser_contract.requires_approval(read_only) is False
    with pytest.raises(ValueError):
        browser_contract.requires_approval("teleport")

    submit = browser_contract.BrowserRequest(
        action=browser_contract.BrowserAction.SUBMIT,
        url="https://example.com/contact",
        fields={"email": "owner@example.com", "password": "do-not-leak"},
    )
    with pytest.raises(browser_contract.ApprovalRequired):
        browser_contract.prepare_action(submit)

    approved = browser_contract.prepare_action(submit, approved="approval-qa-1")
    assert approved["dry_run"] is True
    assert approved["executed"] is False
    assert approved["driver_available"] is False
    assert approved["driver"] is None
    assert approved["requires_approval"] is True
    assert approved["approved"] is True
    assert approved["approval_id"] == "approval-qa-1"
    assert approved["side_effects"] == ["form_submission"]
    assert approved["preview"]["submitted"] is False
    assert approved["preview"]["fields"]["password"] == "***REDACTED***"
    assert "do-not-leak" not in repr(approved)

    fill = browser_contract.prepare_action(
        browser_contract.BrowserRequest(
            action="fill",
            url="https://example.com/apply",
            fields={"name": "Owner", "api_token": "tok-qa-secret"},
        )
    )
    assert fill["preview"]["fields"]["name"] == "Owner"
    assert fill["preview"]["fields"]["api_token"] == "***REDACTED***"
    assert fill["preview"]["submitted"] is False
    assert "tok-qa-secret" not in repr(fill)

    actions = [
        browser_contract.BrowserRequest(action="navigate", url="https://example.com"),
        browser_contract.BrowserRequest(action="snapshot", url="https://example.com"),
        browser_contract.BrowserRequest(
            action="extract", url="https://example.com", instruction="list prices"
        ),
        browser_contract.BrowserRequest(
            action="fill", url="https://example.com", fields={"q": "shoes"}
        ),
        browser_contract.BrowserRequest(
            action="submit", url="https://example.com", fields={"q": "shoes"}
        ),
    ]
    for request in actions:
        needs_approval = browser_contract.requires_approval(request.action)
        result = browser_contract.prepare_action(request, approved=needs_approval)
        assert result["dry_run"] is True
        assert result["executed"] is False
        assert result["driver_available"] is False
        assert result["driver"] is None
        assert result["preview"]["description"].startswith("Would ")
        assert "nothing was navigated" in result["note"]

    with pytest.raises(browser_contract.InvalidBrowserURLError):
        browser_contract.prepare_action(
            browser_contract.BrowserRequest(action="navigate", url="http://127.0.0.1/")
        )

    indexed = {item.name: item for item in capability_context.build_capability_context()}
    browser_cap = indexed["browser_automation"]
    assert browser_cap.available is False
    assert "browser_contract.py" in browser_cap.evidence
    hermes_browser = indexed["hermes_browser"]
    assert hermes_browser.available is False
    assert "historical worker smoke only" in hermes_browser.evidence
    assert "CAPTCHA" in hermes_browser.limitation
    for language in ("en", "bn"):
        rendered = capability_context.render_capability_context(language)
        line = next(
            item for item in rendered.splitlines() if item.startswith("- browser_automation:")
        )
        if language == "en":
            assert "unavailable" in line.casefold()
        else:
            assert "উপলব্ধ নয়" in line


async def test_sensitive_path_and_caption_are_not_delivered(fake_deps, tmp_path: Path) -> None:
    safe = tmp_path / "safe_report.md"
    safe.write_text("# Safe report\n", encoding="utf-8")
    secret_dir = tmp_path / _PROVIDER_KEY
    secret_dir.mkdir()
    secret_in_parent = secret_dir / "report.md"
    secret_in_parent.write_text("# Report\n", encoding="utf-8")
    secret_in_name = tmp_path / f"{_GITHUB_KEY}.pdf"
    secret_in_name.write_bytes(b"%PDF-1.4\n")

    assert agent_tasks.contains_secret(_PROVIDER_KEY)
    assert agent_tasks.contains_secret(_GITHUB_KEY)

    artifacts = [
        _manifest_artifact(safe),
        _manifest_artifact(secret_in_parent),
        _manifest_artifact(secret_in_name),
    ]
    # Even an owner prompt naming the secret-shaped file must not smuggle it out.
    prompt = f"Prepare a report and include {secret_in_name.name}"

    delivered = agent_tasks._telegram_delivery_artifacts(artifacts, prompt)
    assert [artifact.path.name for artifact in delivered] == ["safe_report.md"]
    for artifact in delivered:
        for token in (_PROVIDER_KEY, _GITHUB_KEY):
            assert token not in str(artifact.path)
            assert token not in artifact.path.name

    for declared_partial in (True, False):
        partial = agent_tasks._partial_delivery_artifacts(
            artifacts, prompt, declared_partial=declared_partial
        )
        assert [artifact.path.name for artifact in partial] == ["safe_report.md"]
        for artifact in partial:
            assert _PROVIDER_KEY not in str(artifact.path)
            assert _GITHUB_KEY not in str(artifact.path)

    assert (
        agent_tasks._safe_delivery_text(f"Done. Key: {_PROVIDER_KEY}", _FALLBACK_SUMMARY)
        == _FALLBACK_SUMMARY
    )
    assert agent_tasks._safe_delivery_text("Normal summary", _FALLBACK_SUMMARY) == (
        "Normal summary"
    )

    # The actual partial-delivery payload builder must not leak secret-shaped
    # paths or captions into the durable outbox.
    fake_deps.queue = SpyingQueue()
    partial_artifacts = agent_tasks._partial_delivery_artifacts(
        artifacts, prompt, declared_partial=True
    )
    await agent_tasks._enqueue_partial(fake_deps, "12345", "task-qa-secret", partial_artifacts)
    async with fake_deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
    payloads = [dict(row.payload or {}) for row in rows]
    assert payloads
    assert payloads[0]["text"].startswith(agent_tasks._PARTIAL_REPLY)
    for payload in payloads:
        serialized = json.dumps(payload, ensure_ascii=False)
        for token in (_PROVIDER_KEY, _GITHUB_KEY):
            assert token not in serialized, (
                "secret-shaped value delivered in caption/path: "
                f"{payload.get('caption') or payload.get('path')}"
            )
    documents = [payload for payload in payloads if payload.get("type") == "document"]
    assert [Path(payload["path"]).name for payload in documents] == ["safe_report.md"]
    assert "অসম্পূর্ণ" in documents[0]["caption"]
    assert all("আপনার তৈরি ফাইল" not in payload.get("caption", "") for payload in documents)
