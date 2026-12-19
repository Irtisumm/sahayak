"""Integrated R2 recovery and Telegram outbox acceptance tests (offline only)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from apps import agent_artifact_recovery, agent_tasks
from apps.agent_artifact_recovery import recover_missing_document
from apps.cloud_artifacts import persist_task_artifacts
from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import ArtifactIntegrityError, CloudArtifactError
from core.cloud.store import R2ArtifactStore
from core.cloud.transport import ObjectInfo, ObjectPayload
from core.db.models import Outbox
from core.gateway.outbox import dispatch_outbox
from tests.conftest import SpyingQueue

SLUG = "task-0123456789abcdef"


@dataclass
class _Stored:
    data: bytes
    sha256: str
    content_type: str


class _MemoryTransport:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], _Stored] = {}
        self.calls: list[tuple[str, str]] = []

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        self.calls.append(("head", key))
        item = self.objects.get((bucket, key))
        if item is None:
            return None
        return ObjectInfo(len(item.data), item.sha256, item.content_type)

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        self.calls.append(("put", key))
        self.objects[(bucket, key)] = _Stored(data, sha256, content_type)

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> ObjectPayload | None:
        self.calls.append(("get", key))
        item = self.objects.get((bucket, key))
        if item is None:
            return None
        return ObjectPayload(item.data, len(item.data), item.sha256, item.content_type)


def _config(enabled: bool = True) -> R2ArtifactConfig:
    return R2ArtifactConfig(
        enabled=enabled,
        endpoint="https://r2.example.invalid" if enabled else "",
        bucket="sahayak-test-bucket" if enabled else "",
        access_key_id="offline-access" if enabled else "",
        secret_access_key="offline-secret" if enabled else "",
        max_retries=0,
        retry_backoff_seconds=0,
    )


def _make_task(results: Path) -> tuple[Path, Path, Path]:
    task = results / SLUG
    task.mkdir(parents=True)
    report = task / "nested" / "report.pdf"
    report.parent.mkdir()
    report.write_bytes(b"verified pdf bytes")
    keep = task / "keep.txt"
    keep.write_bytes(b"leave this local file untouched")
    artifacts = [report, keep]
    manifest = {
        "ok": True,
        "summary": "done",
        "artifacts": [
            {
                "path": str(path.resolve()),
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in artifacts
        ],
        "spend": {},
    }
    (task / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return task, report, keep


async def _seed_remote(results: Path, transport: _MemoryTransport) -> R2ArtifactStore:
    _make_task(results)
    store = R2ArtifactStore(_config(), transport)
    await persist_task_artifacts(results / SLUG, store=store)
    return store


async def test_disabled_recovery_has_no_transport_or_local_side_effects(tmp_path: Path) -> None:
    results = tmp_path / "not-created"
    missing = results / SLUG / "missing.pdf"
    transport = _MemoryTransport()

    recovered = await recover_missing_document(
        missing,
        settings=type("Settings", (), {"sahayak_task_results_dir": str(results)})(),
        dedupe_key=f"agent-task:{SLUG}:artifact:0",
        config=_config(False),
        transport=transport,
    )

    assert recovered is False
    assert transport.calls == []
    assert not results.exists()
    assert not missing.exists()


async def test_recovers_one_missing_artifact_with_existing_task_directory(tmp_path: Path) -> None:
    results = tmp_path / "results"
    transport = _MemoryTransport()
    store = await _seed_remote(results, transport)
    task = results / SLUG
    report = task / "nested" / "report.pdf"
    keep = task / "keep.txt"
    original_manifest = (task / "manifest.json").read_bytes()
    original_keep = keep.read_bytes()
    report.unlink()

    recovered = await recover_missing_document(
        report,
        settings=type("Settings", (), {"sahayak_task_results_dir": str(results)})(),
        dedupe_key=f"agent-task:{SLUG}:artifact:0",
        store=store,
    )

    assert recovered is True
    assert report.read_bytes() == b"verified pdf bytes"
    assert keep.read_bytes() == original_keep
    assert (task / "manifest.json").read_bytes() == original_manifest
    assert transport.calls


async def test_concurrent_existing_destination_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    transport = _MemoryTransport()
    store = await _seed_remote(results, transport)
    report = results / SLUG / "nested" / "report.pdf"
    report.unlink()
    real_restore = agent_artifact_recovery.restore_task_artifacts

    async def restore_then_create_conflict(*args: Any, **kwargs: Any) -> Any:
        restored = await real_restore(*args, **kwargs)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_bytes(b"concurrent different content")
        return restored

    monkeypatch.setattr(
        agent_artifact_recovery, "restore_task_artifacts", restore_then_create_conflict
    )

    with pytest.raises(ArtifactIntegrityError):
        await recover_missing_document(
            report,
            settings=type("Settings", (), {"sahayak_task_results_dir": str(results)})(),
            dedupe_key=f"agent-task:{SLUG}:artifact:0",
            store=store,
        )

    assert report.read_bytes() == b"concurrent different content"


async def test_remote_checksum_failure_leaves_destination_missing(tmp_path: Path) -> None:
    results = tmp_path / "results"
    transport = _MemoryTransport()
    store = await _seed_remote(results, transport)
    report = results / SLUG / "nested" / "report.pdf"
    report.unlink()
    artifact_keys = [key for key in transport.objects if key[1].endswith("report.pdf")]
    assert len(artifact_keys) == 1
    stored = transport.objects[artifact_keys[0]]
    transport.objects[artifact_keys[0]] = _Stored(
        b"tampered remote bytes", stored.sha256, stored.content_type
    )

    with pytest.raises(ArtifactIntegrityError):
        await recover_missing_document(
            report,
            settings=type("Settings", (), {"sahayak_task_results_dir": str(results)})(),
            dedupe_key=f"agent-task:{SLUG}:artifact:0",
            store=store,
        )

    assert not report.exists()


def _enable_r2(settings: Any, results: Path) -> None:
    settings.sahayak_task_results_dir = str(results)
    settings.sahayak_r2_enabled = True
    settings.sahayak_r2_endpoint = "https://r2.example.invalid"
    settings.sahayak_r2_bucket = "sahayak-test-bucket"
    settings.sahayak_r2_access_key_id = "offline-access"
    settings.sahayak_r2_secret_access_key = "offline-secret"
    settings.sahayak_r2_max_retries = 0
    settings.sahayak_r2_retry_backoff_seconds = 0


async def _queue_document(deps: Any, path: Path) -> None:
    async with deps.session_factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id="1",
                payload={"type": "document", "path": str(path), "caption": "report"},
                dedupe_key=f"agent-task:{SLUG}:artifact:0",
                status="pending",
            )
        )
        await session.commit()


async def test_outbox_recovers_then_marks_sent_only_after_telegram_success(
    fake_deps: Any, mock: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    transport = _MemoryTransport()
    await _seed_remote(results, transport)
    report = results / SLUG / "nested" / "report.pdf"
    report.unlink()
    _enable_r2(fake_deps.settings, results)
    monkeypatch.setattr("apps.cloud_artifacts.create_boto3_transport", lambda config: transport)
    await _queue_document(fake_deps, report)
    mock.override("sendDocument", httpx.Response(500, json={"ok": False}))

    assert await dispatch_outbox(fake_deps) == 0
    assert report.read_bytes() == b"verified pdf bytes"
    async with fake_deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row is not None
        assert row.status == "pending"
        assert row.attempts == 1
        row.next_try_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()

    mock._overrides.pop("sendDocument", None)
    assert await dispatch_outbox(fake_deps) == 1
    assert len(mock.sent_documents) == 1
    async with fake_deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row is not None
        assert row.status == "sent"


async def test_outbox_recovery_failure_is_retryable_and_never_sent(
    fake_deps: Any, mock: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    transport = _MemoryTransport()
    await _seed_remote(results, transport)
    report = results / SLUG / "nested" / "report.pdf"
    report.unlink()
    for key, stored in list(transport.objects.items()):
        if key[1].endswith("report.pdf"):
            transport.objects[key] = _Stored(b"bad", stored.sha256, stored.content_type)
    _enable_r2(fake_deps.settings, results)
    monkeypatch.setattr("apps.cloud_artifacts.create_boto3_transport", lambda config: transport)
    await _queue_document(fake_deps, report)

    assert await dispatch_outbox(fake_deps) == 0

    assert mock.sent_documents == []
    assert not report.exists()
    async with fake_deps.session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row is not None
        assert row.status == "pending"
        assert row.attempts == 1


async def test_archive_failure_does_not_change_accepted_task_outbox(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = tmp_path / "runner.py"
    runner.write_text("# mocked\n", encoding="utf-8")
    token = tmp_path / "bridge.token"
    token.write_text("not-read-by-sahayak", encoding="utf-8")
    results = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results))
    monkeypatch.delenv("SAHAYAK_TASK_LEDGER", raising=False)
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    prompt = "create a PDF report"
    slug = agent_tasks._task_slug("12345", prompt)
    _make_task(results)
    # Use the slug generated for this request rather than the fixture default.
    fixture_task = results / SLUG
    actual_task = results / slug
    fixture_task.rename(actual_task)
    manifest_path = actual_task / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["artifacts"]:
        entry["path"] = entry["path"].replace(str(fixture_task), str(actual_task))
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    async def no_subprocess(*args: Any, **kwargs: Any) -> None:
        return None

    async def archive_fails(*args: Any, **kwargs: Any) -> None:
        raise CloudArtifactError("offline archive failure")

    monkeypatch.setattr(agent_tasks, "_run_subprocess", no_subprocess)
    monkeypatch.setattr(agent_tasks, "persist_task_artifacts", archive_fails)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    async with fake_deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
    assert len(rows) == 4
    assert [row.dedupe_key for row in rows] == [
        f"agent-task:{slug}:ack",
        f"agent-task:{slug}:summary",
        f"agent-task:{slug}:artifact:0",
        f"agent-task:{slug}:artifact:1",
    ]
    assert all(row.status == "pending" for row in rows)
