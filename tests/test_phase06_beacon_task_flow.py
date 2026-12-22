"""Offline Beacon website-publishing tests for the Telegram agent task flow.

No live network, provider, Telegram, or credential is used: the runner is a
fake process, the durable delivery path uses the in-memory SQLite outbox, and
all Beacon HTTP traffic goes through ``httpx.MockTransport`` (via ``FakeBeacon``).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from apps import agent_tasks, website_publishing
from apps.agent_tasks import ManifestArtifact
from apps.website_publishing import (
    SiteArtifactError,
    derive_site_slug,
    is_safe_site_relpath,
)
from core.db.models import Outbox
from core.publishing.beacon import BeaconConfig, BeaconError, InvalidSlugError, slug_is_valid
from core.publishing.beacon.config import ENV_NAMES
from tests.conftest import SpyingQueue
from tests.test_phase06_beacon import API_KEY, LEAK_MARKER, FakeBeacon

_PROMPT = "আমার জন্য একটি ওয়েবসাইট বানাও"
_OWNER = "12345"
_SUMMARY = "সাইট তৈরি হয়েছে।"


@pytest.fixture(autouse=True)
def _clear_beacon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)


class FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.pid = 43210
        self.returncode = returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


def _configure_task_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, str]:
    runner = tmp_path / "acceptance" / "run_acceptance.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("# mocked: never executed by tests\n", encoding="utf-8")
    token_file = tmp_path / "bridge.token"
    token_file.write_text("mock-bridge-token", encoding="utf-8")
    results_dir = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results_dir))
    for name in (
        "SAHAYAK_TASK_LEDGER",
        "SAHAYAK_TASK_NETWORK",
        "SAHAYAK_TASK_BRIDGE_URL",
        "SAHAYAK_TASK_RESEARCH_PROXY",
        "SAHAYAK_TASK_SKILLS_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    slug = agent_tasks._task_slug(_OWNER, _PROMPT)
    return results_dir, slug


def _install_fake_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)


def _enable_beacon(monkeypatch: pytest.MonkeyPatch, *, slug: str = "") -> None:
    monkeypatch.setenv("SAHAYAK_BEACON_ENABLED", "true")
    monkeypatch.setenv("SAHAYAK_BEACON_API_KEY", API_KEY)
    if slug:
        monkeypatch.setenv("SAHAYAK_BEACON_SLUG", slug)


def _wire_transport(monkeypatch: pytest.MonkeyPatch, fake: FakeBeacon) -> None:
    real_publish_task_site = website_publishing.publish_task_site

    async def wired(*args: Any, **kwargs: Any) -> Any:
        return await real_publish_task_site(*args, transport=fake.transport, **kwargs)

    monkeypatch.setattr(website_publishing, "publish_task_site", wired)


def _record(path: Path, *, raw_path: str | None = None) -> dict[str, Any]:
    data = path.read_bytes()
    return {
        "path": raw_path if raw_path is not None else str(path.resolve()),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _write_task(
    task_dir: Path,
    files: dict[str, bytes],
    *,
    summary: str = _SUMMARY,
    extra: list[tuple[Path, str | None]] | None = None,
) -> list[Path]:
    task_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    records: list[dict[str, Any]] = []
    for relative, data in files.items():
        path = task_dir / Path(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        written.append(path)
        records.append(_record(path))
    for path, raw_path in extra or []:
        written.append(path)
        records.append(_record(path, raw_path=raw_path))
    payload = {
        "ok": True,
        "summary": summary,
        "artifacts": records,
        "spend": {"requests": 1},
    }
    (task_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    return written


def _load_artifacts(task_dir: Path) -> list[ManifestArtifact]:
    payload = json.loads((task_dir / "manifest.json").read_text(encoding="utf-8"))
    return [ManifestArtifact.model_validate(item) for item in payload["artifacts"]]


async def _outbox_payloads(deps: Any) -> list[dict[str, Any]]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
        return [dict(row.payload or {}) for row in rows]


async def test_disabled_beacon_reads_no_site_files_and_preserves_delivery(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    task_dir = results_dir / slug
    files = {
        "workspace/index.html": b"<!doctype html><h1>Site</h1>",
        "workspace/assets/app.js": b"console.log('ok');",
        "evidence/screenshot.txt": b"evidence",
        "session/transcript.json": b"{}",
    }
    artifact_paths = _write_task(task_dir, files)

    def forbidden_stage(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Beacon staging must not run while Beacon is disabled")

    async def forbidden_publish(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("publish must not be called while Beacon is disabled")

    monkeypatch.setattr(website_publishing, "_stage_site", forbidden_stage)
    monkeypatch.setattr(website_publishing, "publish_generated_site", forbidden_publish)
    fake_deps.queue = SpyingQueue()
    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert payloads[1]["text"] == _SUMMARY
    assert all("beacon.host" not in str(payload.get("text", "")) for payload in payloads)
    assert [payload["path"] for payload in payloads[2:]] == [
        str(path.resolve()) for path in artifact_paths
    ]
    assert fake_deps.queue.enqueued
    assert fake_deps.queue.enqueued[0][0] == "dispatch_outbox"
    assert not any(entry.get("event") == "agent_task.beacon_publish_failed" for entry in logs)


async def test_successful_site_publish_puts_live_url_in_summary_and_excludes_sensitive_files(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    files = {
        "workspace/index.html": b"<!doctype html><h1>Site</h1>",
        "workspace/assets/app.js": b"console.log('ok');",
        "workspace/styles.css": b"body { color: #142B43; }",
        "workspace/debug.log": b"log that must stay local",
        "workspace/credentials.json": b'{"token": "local"}',
        "workspace/.env": b"SAHAYAK_KEY=must-stay-local",
        "workspace/manifest.json": b"{}",
        "workspace/evidence/raw.txt": b"evidence inside workspace",
        "evidence/notes.txt": b"top-level evidence",
        "session/transcript.json": b"{}",
    }
    _write_task(task_dir, files)
    derived = derive_site_slug(slug)
    fake = FakeBeacon(slug=derived)
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    manifest_artifacts = [
        ManifestArtifact.model_validate(item)
        for item in json.loads((task_dir / "manifest.json").read_text(encoding="utf-8"))[
            "artifacts"
        ]
    ]
    delivery_paths = [
        artifact.path
        for artifact in agent_tasks._telegram_delivery_artifacts(manifest_artifacts, _PROMPT)
    ]
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(delivery_paths)
    )
    live_url = f"https://{derived}.beacon.host"
    assert payloads[1]["text"].startswith(_SUMMARY)
    assert live_url in payloads[1]["text"]
    assert [payload["path"] for payload in payloads[2:]] == [
        str(path.resolve()) for path in delivery_paths
    ]
    assert "workspace/debug.log" not in [path.as_posix() for path in delivery_paths]
    assert "workspace/credentials.json" not in [path.as_posix() for path in delivery_paths]
    assert "workspace/.env" not in [path.as_posix() for path in delivery_paths]
    assert "workspace/manifest.json" not in [path.as_posix() for path in delivery_paths]
    assert [entry[0] for entry in fake_deps.queue.enqueued] == [
        "dispatch_outbox",
        "dispatch_outbox",
    ]

    creates = [
        call
        for call in fake.calls
        if call[0] == "POST" and call[1] == "https://beacon.host/v1/sites"
    ]
    assert len(creates) == 1
    create_payload = json.loads(creates[0][3].decode("utf-8"))
    assert create_payload["slug"] == derived
    assert set(fake.uploads) == {"index.html", "assets/app.js", "styles.css"}
    assert fake.uploads["index.html"][0] == files["workspace/index.html"]
    assert fake.uploads["assets/app.js"][0] == files["workspace/assets/app.js"]
    assert fake.uploads["styles.css"][0] == files["workspace/styles.css"]
    for forbidden in (
        "debug.log",
        "credentials.json",
        ".env",
        "manifest.json",
        "evidence/raw.txt",
        "evidence/notes.txt",
        "session/transcript.json",
    ):
        assert forbidden not in fake.uploads
        assert all(forbidden not in entry["path"] for entry in create_payload["files"])


async def test_non_website_task_with_beacon_enabled_is_unaffected(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    summary = "রিপোর্ট তৈরি হয়েছে।"
    artifact_paths = _write_task(
        task_dir,
        {"report.pdf": b"%PDF-mock", "notes.txt": b"plain notes"},
        summary=summary,
    )
    fake = FakeBeacon()
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == summary
    assert fake.calls == []
    assert not any(entry.get("event") == "agent_task.beacon_publish_failed" for entry in logs)


async def test_publish_failure_is_non_gating_and_logs_only_safe_fields(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    artifact_paths = _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Site</h1>",
            "workspace/assets/app.js": b"console.log('ok');",
        },
    )
    derived = derive_site_slug(slug)
    fake = FakeBeacon(
        slug=derived,
        create_status=401,
        create_error_body={
            "error": "unauthorized",
            "code": "unauthorized",
            "detail": LEAK_MARKER,
        },
    )
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == _SUMMARY
    assert "beacon.host" not in payloads[1]["text"]
    failed = [entry for entry in logs if entry.get("event") == "agent_task.beacon_publish_failed"]
    assert len(failed) == 1
    entry = failed[0]
    assert entry["error_code"] == "http_error"
    assert entry["status"] == 401
    assert set(entry) <= {
        "event",
        "log_level",
        "task_slug",
        "error_code",
        "retryable",
        "ambiguous",
        "status",
        "provider_code",
    }
    assert LEAK_MARKER not in repr(logs)
    assert API_KEY not in repr(logs)
    assert LEAK_MARKER not in repr(payloads)
    assert len(fake.calls) == 1
    assert not any(call[0] == "PUT" for call in fake.calls)


async def test_ambiguous_finalize_is_reported_without_retry_and_does_not_break_delivery(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    artifact_paths = _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Site</h1>",
            "workspace/assets/app.js": b"console.log('ok');",
        },
    )
    derived = derive_site_slug(slug)
    fake = FakeBeacon(
        slug=derived,
        finalize_status=500,
        finalize_error_body={"error": "internal", "detail": LEAK_MARKER},
    )
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == _SUMMARY
    assert "beacon.host" not in payloads[1]["text"]
    failed = [entry for entry in logs if entry.get("event") == "agent_task.beacon_publish_failed"]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "outcome_unknown"
    assert failed[0]["ambiguous"] is True
    assert failed[0]["retryable"] is False
    assert LEAK_MARKER not in repr(logs)
    assert API_KEY not in repr(logs)

    assert sum(call[0] == "POST" and call[1].endswith("/finalize") for call in fake.calls) == 1
    assert (
        sum(call[0] == "POST" and call[1] == "https://beacon.host/v1/sites" for call in fake.calls)
        == 1
    )
    assert sum(call[0] == "PUT" for call in fake.calls) == 2


def test_slug_derivation_and_validation() -> None:
    first = derive_site_slug("task-0123456789abcdef")
    second = derive_site_slug("task-0123456789abcdef")
    other = derive_site_slug("task-fedcba9876543210")
    assert first == second
    assert first != other
    assert first.startswith("sahayak-site-")
    assert slug_is_valid(first) and slug_is_valid(other)
    assert derive_site_slug("task-ignored", "explicit-site-01") == "explicit-site-01"
    for bad in ("Bad_Slug", "../evil", "http://evil.example", "ab", " a "):
        with pytest.raises(InvalidSlugError):
            derive_site_slug("task-x", bad)
    with pytest.raises(InvalidSlugError):
        derive_site_slug("")


def test_site_path_safety_rejects_traversal_and_sensitive_files() -> None:
    assert is_safe_site_relpath("index.html")
    assert is_safe_site_relpath("assets/app.js")
    assert is_safe_site_relpath("styles/tokens.css")
    assert is_safe_site_relpath("tokens.css")
    for bad in (
        "",
        "../index.html",
        "assets/../../secret",
        "/index.html",
        "assets\\app.js",
        "evidence/x.html",
        "workspace/evidence/x.txt",
        "session/x.json",
        "logs/a.txt",
        "manifest.json",
        "debug.log",
        "credentials.json",
        ".env",
        ".env.local",
        "secrets.json",
        "session-1.json",
        "evidence.txt",
        "assets/key.pem",
        ".credentials.json",
        ".manifest.json",
        "logs.txt",
        "log-1.txt",
        "token-abc.json",
    ):
        assert not is_safe_site_relpath(bad), bad


async def test_traversal_and_outside_site_artifacts_do_not_publish(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True)
    (task_dir / "workspace").mkdir()
    outside_root = (task_dir / "workspace" / ".." / ".." / "outside").resolve()
    (outside_root / "assets").mkdir(parents=True)
    outside_index = outside_root / "index.html"
    outside_asset = outside_root / "assets" / "app.js"
    outside_index.write_bytes(b"<!doctype html><h1>Outside</h1>")
    outside_asset.write_bytes(b"console.log('outside');")
    escape_index = task_dir / "workspace" / ".." / ".." / "outside" / "index.html"
    artifact_paths = _write_task(
        task_dir,
        {},
        extra=[
            (escape_index, str(escape_index)),
            (outside_asset, None),
        ],
    )
    fake = FakeBeacon(slug="should-not-publish")
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == _SUMMARY
    assert fake.calls == []
    assert not any(entry.get("event") == "agent_task.beacon_publish_failed" for entry in logs)


async def test_symlink_site_artifact_is_refused_without_network(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-link"
    original_bytes = b"<!doctype html><h1>Site</h1>"
    _write_task(task_dir, {"workspace/index.html": original_bytes})
    artifacts = _load_artifacts(task_dir)
    index_path = task_dir / "workspace" / "index.html"
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside content")
    link_target = task_dir.resolve() / "workspace" / "index.html"
    original_is_link = website_publishing._is_link
    try:
        index_path.unlink()
        os.symlink(outside, index_path)
    except (OSError, NotImplementedError):
        index_path.write_bytes(original_bytes)

    def link_detecting(path: Path) -> bool:
        return path == link_target or original_is_link(path)

    website_publishing._is_link = link_detecting
    try:
        config = BeaconConfig(enabled=True, api_key=API_KEY)
        fake = FakeBeacon(slug=derive_site_slug("task-symlink"))
        with pytest.raises(SiteArtifactError):
            await website_publishing.publish_task_site(
                task_dir=task_dir,
                artifacts=artifacts,
                task_slug="task-symlink",
                config=config,
                transport=fake.transport,
            )
        assert fake.calls == []
    finally:
        website_publishing._is_link = original_is_link


async def test_explicit_configured_slug_is_respected(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-explicit"
    _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Site</h1>",
            "workspace/assets/app.js": b"console.log('ok');",
        },
    )
    config = BeaconConfig(enabled=True, api_key=API_KEY, slug="explicit-site-01")
    fake = FakeBeacon(slug="explicit-site-01")
    result = await website_publishing.publish_task_site(
        task_dir=task_dir,
        artifacts=_load_artifacts(task_dir),
        task_slug="task-ignored-for-explicit-slug",
        config=config,
        transport=fake.transport,
    )
    assert result is not None
    assert result.slug == "explicit-site-01"
    assert result.url == "https://explicit-site-01.beacon.host"
    creates = [
        call
        for call in fake.calls
        if call[0] == "POST" and call[1] == "https://beacon.host/v1/sites"
    ]
    assert len(creates) == 1
    assert json.loads(creates[0][3].decode("utf-8"))["slug"] == "explicit-site-01"


async def test_disabled_config_object_skips_missing_site_without_reading(
    tmp_path: Path,
) -> None:
    result = await website_publishing.publish_task_site(
        task_dir=tmp_path / "does-not-exist",
        artifacts=[],
        task_slug="task-disabled",
        config=BeaconConfig(enabled=False),
    )
    assert result is None
    assert not (tmp_path / "does-not-exist").exists()
    assert isinstance(SiteArtifactError("x"), BeaconError)


async def test_outside_path_resolving_inside_task_is_not_published(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Inside</h1>",
            "workspace/assets/app.js": b"console.log('inside');",
        },
    )
    inside_index = (task_dir / "workspace" / "index.html").resolve()
    outside_alias = tmp_path / "alias-index.html"
    manifest_path = task_dir / "manifest.json"
    manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest_payload["artifacts"]:
        if Path(entry["path"]).name == "index.html":
            entry["path"] = str(outside_alias)
    manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")

    original_resolve = Path.resolve

    def aliased_resolve(path: Path, strict: bool = False) -> Path:
        if os.path.normcase(str(path)) == os.path.normcase(str(outside_alias)):
            return inside_index
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", aliased_resolve)
    fake = FakeBeacon(slug=derive_site_slug(slug))
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert payloads[1]["text"] == _SUMMARY
    assert fake.calls == []
    assert not any(entry.get("event") == "agent_task.beacon_publish_failed" for entry in logs)


async def test_invalid_beacon_config_fails_closed_without_site_reads_and_delivers(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    monkeypatch.setenv("SAHAYAK_BEACON_ENABLED", "true")
    monkeypatch.delenv("SAHAYAK_BEACON_API_KEY", raising=False)
    task_dir = results_dir / slug
    artifact_paths = _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Site</h1>",
            "workspace/assets/app.js": b"console.log('ok');",
        },
    )

    def forbidden_stage(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Beacon staging must not run with invalid configuration")

    async def forbidden_publish(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("publish must not be called without a valid API key")

    monkeypatch.setattr(website_publishing, "_stage_site", forbidden_stage)
    monkeypatch.setattr(website_publishing, "publish_generated_site", forbidden_publish)
    fake_deps.queue = SpyingQueue()
    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == _SUMMARY
    failed = [entry for entry in logs if entry.get("event") == "agent_task.beacon_publish_failed"]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "configuration_invalid"
    assert failed[0]["ambiguous"] is False
    assert API_KEY not in repr(logs)


async def test_failed_manifest_does_not_publish_even_when_beacon_enabled(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    _write_task(
        task_dir,
        {"workspace/index.html": b"<!doctype html><h1>Site</h1>"},
        summary="will not be delivered",
    )
    manifest_path = task_dir / "manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["ok"] = False
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    fake = FakeBeacon(slug=derive_site_slug(slug))
    _wire_transport(monkeypatch, fake)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert len(payloads) == 2
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert "সম্পূর্ণ করা যায়নি" in payloads[1]["text"]
    assert "কারণ" in payloads[1]["text"]
    assert fake.calls == []
    assert not any(entry.get("event") == "agent_task.beacon_publish_failed" for entry in logs)


async def test_unexpected_publish_error_is_safe_and_r2_archival_still_runs(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    results_dir, slug = _configure_task_env(monkeypatch, tmp_path)
    _install_fake_runner(monkeypatch)
    _enable_beacon(monkeypatch)
    task_dir = results_dir / slug
    artifact_paths = _write_task(
        task_dir,
        {
            "workspace/index.html": b"<!doctype html><h1>Site</h1>",
            "workspace/assets/app.js": b"console.log('ok');",
        },
    )

    async def boom(**kwargs: Any) -> Any:
        raise RuntimeError(f"secret {LEAK_MARKER} {API_KEY}")

    monkeypatch.setattr(website_publishing, "publish_task_site", boom)
    archived: list[Path] = []

    async def fake_persist(path: Path, *, config: Any) -> None:
        archived.append(path)

    monkeypatch.setattr(agent_tasks, "persist_task_artifacts", fake_persist)
    fake_deps.queue = SpyingQueue()

    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, _OWNER, _PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == (
        ["text", "text"] + ["document"] * len(artifact_paths)
    )
    assert payloads[1]["text"] == _SUMMARY
    failed = [entry for entry in logs if entry.get("event") == "agent_task.beacon_publish_failed"]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "unexpected_error"
    assert failed[0]["error_type"] == "RuntimeError"
    assert failed[0]["ambiguous"] is False
    assert LEAK_MARKER not in repr(logs)
    assert API_KEY not in repr(logs)
    assert LEAK_MARKER not in repr(payloads)
    assert [path.resolve() for path in archived] == [task_dir.resolve()]


def test_beacon_api_key_is_not_exposed_to_runner_subprocess_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_beacon(monkeypatch)
    env = agent_tasks._runner_environment()
    assert "SAHAYAK_BEACON_API_KEY" not in env
    assert API_KEY not in repr(env)
