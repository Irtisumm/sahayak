"""Mocked Hermes agent-task routing, subprocess, manifest, and secrecy tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from apps import agent_tasks
from apps.agent_tasks import AgentTaskAcknowledgement, AgentTaskConfig
from apps.worker import handlers
from core.channels.schema import Sender, UnifiedMessage
from core.db.models import Message, Outbox, Task
from core.models.provider_registry import PricingMetadata, ProviderConfig, canonical_config_hash
from tests.conftest import SpyingQueue, bootstrap_owner

_TOKEN_CONTENT = "mock-bridge-token-that-must-not-leak"
_MESSAGE_IDS = count(20_000)
_TASK_PROMPT = "আমার জন্য একটি পোর্টফোলিও ওয়েবসাইট বানাও"


class FakeProcess:
    def __init__(self, returncode: int = 0, *, hang: bool = False) -> None:
        self.pid = 43210
        self.returncode: int | None = returncode
        self.hang = hang

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.hang:
            await asyncio.sleep(3600)
        # Deliberately secret-shaped output proves the parent never logs it.
        return _TOKEN_CONTENT.encode(), b""

    async def wait(self) -> int:
        return int(self.returncode or 0)

    def kill(self) -> None:
        self.returncode = -9


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    timeout_seconds: float | None = None,
) -> tuple[Path, Path, Path]:
    runner = tmp_path / "acceptance" / "run_acceptance.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("# mocked: never executed by tests\n", encoding="utf-8")
    token_file = tmp_path / "bridge.token"
    token_file.write_text(_TOKEN_CONTENT, encoding="utf-8")
    results_dir = tmp_path / "results"
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(runner))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("SAHAYAK_TASK_RESULTS_DIR", str(results_dir))
    monkeypatch.delenv("SAHAYAK_TASK_LEDGER", raising=False)
    if timeout_seconds is not None:
        config = AgentTaskConfig(
            runner=runner.resolve(),
            token_file=token_file,
            results_dir=results_dir,
            timeout_seconds=timeout_seconds,
        )
        monkeypatch.setattr(
            AgentTaskConfig,
            "from_env",
            classmethod(lambda cls, settings=None: config),
        )
    return runner, token_file, results_dir


def _write_manifest(
    results_dir: Path,
    slug: str,
    artifacts: list[Path],
    *,
    summary: str = "ওয়েবসাইট তৈরি হয়েছে।",
    ok: bool = True,
    status: str | None = None,
    partial: bool = False,
) -> Path:
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True)
    manifest = task_dir / "manifest.json"
    payload = {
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
        "status": status,
        "partial": partial,
    }
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    return manifest


def _owner_message(text: str) -> dict[str, Any]:
    message_id = next(_MESSAGE_IDS)
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": 1700000000,
            "text": text,
        },
    }


async def _drain_background_tasks() -> None:
    while agent_tasks._BACKGROUND_TASKS:
        await asyncio.gather(*tuple(agent_tasks._BACKGROUND_TASKS))


async def _process_owner_text(deps, text: str) -> SpyingQueue:
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)
    await deps.gateway.ingest("telegram", _owner_message(text))
    event_id = spy.enqueued[0][1]["event_id"]
    await handlers.process_event(deps, event_id=event_id)
    await _drain_background_tasks()
    return spy


async def _outbox_payloads(deps) -> list[dict[str, Any]]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(Outbox).order_by(Outbox.id))).scalars().all()
        return [dict(row.payload or {}) for row in rows]


@pytest.mark.parametrize(
    "text",
    [
        _TASK_PROMPT,
        "একটি PDF বানাও",
        "আমার জন্য এক্সেল স্প্রেডশিট তৈরি কর",
        "research this topic and create a report",
        "create an Excel spreadsheet",
        "build a website",
        "আমার জন্য কোড তৈরি কর",
        "একটি রিপোর্ট বানাও",
        "create a document file",
    ],
)
def test_task_intent_positive(text: str) -> None:
    assert handlers._task_intent(text)


@pytest.mark.parametrize(
    "text",
    [
        "কেমন আছো?",
        "website কী?",
        "build me a portfolio",
        "create",
        "PDF",
        "explain this codebase",
        "research",
    ],
)
def test_task_intent_negative(text: str) -> None:
    assert not handlers._task_intent(text)


def test_missing_or_relative_runner_disables_feature(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(tmp_path / "missing.py"))
    assert not agent_tasks.agent_task_enabled(fake_deps)
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", "relative/run_acceptance.py")
    assert not agent_tasks.agent_task_enabled(fake_deps)


def test_ledger_requires_an_absolute_existing_json_path(monkeypatch, tmp_path: Path) -> None:
    _configure(monkeypatch, tmp_path)
    for candidate in (
        "relative-ledger.json",
        str(tmp_path / "ledger.txt"),
        str(tmp_path / "missing.json"),
    ):
        monkeypatch.setenv("SAHAYAK_TASK_LEDGER", candidate)
        config = AgentTaskConfig.from_env()
        assert config.ledger is None
        assert not config.enabled

    ledger = tmp_path / "authorized.json"
    ledger.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SAHAYAK_TASK_LEDGER", str(ledger))
    config = AgentTaskConfig.from_env()
    assert config.ledger == ledger.resolve()
    assert config.enabled


def test_missing_or_relative_token_file_disables_feature(monkeypatch, tmp_path: Path) -> None:
    _configure(monkeypatch, tmp_path)
    for candidate in ("", "relative.token", str(tmp_path / "missing.token")):
        monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN_FILE", candidate)
        assert not AgentTaskConfig.from_env().enabled


async def test_disabled_feature_preserves_normal_chat_fallthrough(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SAHAYAK_ACCEPTANCE_RUNNER", str(tmp_path / "missing.py"))
    monkeypatch.delenv("SAHAYAK_BRIDGE_TOKEN", raising=False)

    await _process_owner_text(fake_deps, "ওয়েবসাইট বানাও")

    payloads = await _outbox_payloads(fake_deps)
    assert len(payloads) == 1
    assert "[fake]" in payloads[0]["text"]
    assert agent_tasks._BACKGROUND_TASKS == set()


async def test_enabled_intent_schedules_without_duplicate_normal_reply(
    fake_deps, monkeypatch
) -> None:
    scheduled: list[tuple[str, str]] = []
    normal_replies: list[str] = []
    monkeypatch.setattr(handlers, "agent_task_enabled", lambda deps: True)
    monkeypatch.setattr(
        handlers,
        "schedule_agent_task",
        lambda deps, chat_id, text: scheduled.append((chat_id, text)),
    )

    async def record_normal_reply(session, conversation_id, chat_id, text, event_id) -> None:
        normal_replies.append(text)

    monkeypatch.setattr(handlers, "_enqueue_reply", record_normal_reply)

    await _process_owner_text(fake_deps, _TASK_PROMPT)

    assert scheduled == [("12345", _TASK_PROMPT)]
    assert normal_replies == []


async def test_task_success_enqueues_one_ack_summary_and_documents(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    runner, token_file, results_dir = _configure(monkeypatch, tmp_path)
    ledger = tmp_path / "fresh-ledger.json"
    ledger.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SAHAYAK_TASK_LEDGER", str(ledger))
    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "")
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    slug = agent_tasks._task_slug("12345", _TASK_PROMPT)
    site = tmp_path / "site.zip"
    site.write_bytes(b"mock website archive")
    report = tmp_path / "report.pdf"
    report.write_bytes(b"mock pdf")
    _write_manifest(results_dir, slug, [site, report])
    process = FakeProcess()
    calls: list[dict[str, Any]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append({"args": args, "kwargs": kwargs})
        return process

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    original_read_text = Path.read_text

    def guarded_read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if path in {token_file, ledger}:
            raise AssertionError("runner input files must never be read by Sahayak")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    fake_deps.queue = SpyingQueue()
    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == [
        "text",
        "text",
        "document",
        "document",
    ]
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert sum(payload.get("text") == agent_tasks.TASK_ACK for payload in payloads) == 1
    assert payloads[1]["text"] == "ওয়েবসাইট তৈরি হয়েছে।"
    assert [payload["path"] for payload in payloads[2:]] == [
        str(site.resolve()),
        str(report.resolve()),
    ]
    assert all("ফাইল" in payload["caption"] for payload in payloads[2:])
    assert len(calls) == 1
    argv = calls[0]["args"]
    expected_launcher = "py" if agent_tasks.os.name == "nt" else agent_tasks.sys.executable
    assert argv == (
        expected_launcher,
        str(runner.resolve()),
        "--custom-prompt",
        _TASK_PROMPT
        + agent_tasks.TASK_RUNTIME_GUARD
        + agent_tasks.time_budget_note(agent_tasks.TASK_TIMEOUT_SECONDS),
        "--task-slug",
        slug,
        "--results-dir",
        str(results_dir.resolve()),
        "--token-file",
        str(token_file),
        "--model",
        "sahayak-qwen37-flash",
        "--timeout",
        str(int(agent_tasks.TASK_TIMEOUT_SECONDS)),
        "--ledger",
        str(ledger.resolve()),
        "--network",
        "bridge",
        "--bridge-url",
        agent_tasks.TASK_DEFAULT_BRIDGE_URL,
        # 2026-12-22: every run is seeded with state/requirements.json (the
        # owner's verbatim request) so the worker never works from a summary.
        "--seed-dir",
        str((results_dir / slug / "seed").resolve()),
    )
    seed_requirements = results_dir / slug / "seed" / "state" / "requirements.json"
    assert seed_requirements.is_file()
    sealed = json.loads(seed_requirements.read_text(encoding="utf-8"))
    assert sealed["original_request"] == _TASK_PROMPT
    assert calls[0]["kwargs"]["stdin"] is agent_tasks.subprocess.DEVNULL
    assert _TOKEN_CONTENT not in repr(logs)


async def test_unconfigured_ledger_preserves_runner_invocation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner, token_file, _ = _configure(monkeypatch, tmp_path)
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    config = AgentTaskConfig.from_env()

    await agent_tasks._run_subprocess(config, "task-default", "create a file")

    assert config.ledger is None
    assert len(calls) == 1
    argv = calls[0]
    assert "--ledger" not in argv
    expected_launcher = "py" if agent_tasks.os.name == "nt" else agent_tasks.sys.executable
    assert argv[:2] == (expected_launcher, str(runner.resolve()))
    assert argv[argv.index("--token-file") + 1] == str(token_file)
    assert _TOKEN_CONTENT not in repr(calls)


async def test_cloud_worker_options_reach_real_runner_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _runner, _token_file, _ = _configure(monkeypatch, tmp_path)
    skills = tmp_path / "persistent-skills"
    skills.mkdir()
    monkeypatch.setenv("SAHAYAK_TASK_NETWORK", agent_tasks.TASK_INTERNAL_NETWORK)
    monkeypatch.setenv("SAHAYAK_TASK_BRIDGE_URL", "http://172.30.0.2:8791")
    monkeypatch.setenv("SAHAYAK_TASK_RESEARCH_PROXY", agent_tasks.TASK_INTERNAL_RESEARCH_PROXY)
    monkeypatch.setenv("SAHAYAK_TASK_SKILLS_DIR", str(skills))
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    config = AgentTaskConfig.from_env()
    assert config.enabled

    await agent_tasks._run_subprocess(config, "task-cloud", "create a file")

    argv = calls[0]
    assert argv[argv.index("--network") + 1] == agent_tasks.TASK_INTERNAL_NETWORK
    assert argv[argv.index("--bridge-url") + 1] == agent_tasks.TASK_INTERNAL_BRIDGE_URL
    assert argv[argv.index("--research-proxy") + 1] == agent_tasks.TASK_INTERNAL_RESEARCH_PROXY
    assert argv[argv.index("--skills-dir") + 1] == str(skills.resolve())
    assert _TOKEN_CONTENT not in repr(calls)


@pytest.mark.parametrize("missing", ["research", "skills"])
def test_internal_worker_requires_research_and_persistent_skills(
    missing: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    skills = tmp_path / "persistent-skills"
    skills.mkdir()
    monkeypatch.setenv("SAHAYAK_TASK_NETWORK", agent_tasks.TASK_INTERNAL_NETWORK)
    monkeypatch.setenv("SAHAYAK_TASK_BRIDGE_URL", agent_tasks.TASK_INTERNAL_BRIDGE_URL)
    monkeypatch.setenv(
        "SAHAYAK_TASK_RESEARCH_PROXY",
        "" if missing == "research" else agent_tasks.TASK_INTERNAL_RESEARCH_PROXY,
    )
    monkeypatch.setenv("SAHAYAK_TASK_SKILLS_DIR", "" if missing == "skills" else str(skills))

    config = AgentTaskConfig.from_env()
    assert config.runner is None
    assert not config.enabled


async def test_linux_runner_uses_current_python_and_new_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner, _, _ = _configure(monkeypatch, tmp_path)
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append((args, kwargs))
        return FakeProcess()

    config = AgentTaskConfig.from_env()
    monkeypatch.setattr(agent_tasks.os, "name", "posix")
    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)

    await agent_tasks._run_subprocess(config, "task-linux", "create a file")

    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:2] == (agent_tasks.sys.executable, str(runner.resolve()))
    assert kwargs["start_new_session"] is True
    assert "creationflags" not in kwargs


async def test_nonzero_subprocess_enqueues_bengali_failure(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    fake_deps.queue = SpyingQueue()

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=7)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    with capture_logs() as logs:
        await agent_tasks.run_agent_task(fake_deps, "12345", "একটি PDF বানাও")

    payloads = await _outbox_payloads(fake_deps)
    assert len(payloads) == 2
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    # 2026-12-22: the failure explains itself (reason + resume path).
    assert "সম্পূর্ণ করা যায়নি" in payloads[1]["text"]
    assert "কারণ" in payloads[1]["text"]
    assert _TOKEN_CONTENT not in repr(logs)


async def test_timeout_kills_process_tree_and_enqueues_failure(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path, timeout_seconds=0.01)
    fake_deps.queue = SpyingQueue()
    process = FakeProcess(hang=True)
    killed: list[int] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return process

    async def fake_kill_tree(child: FakeProcess) -> None:
        killed.append(child.pid)
        child.returncode = -9

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(agent_tasks, "_kill_process_tree", fake_kill_tree)

    await agent_tasks.run_agent_task(fake_deps, "12345", "একটি PDF বানাও")

    assert killed == [process.pid]
    payloads = await _outbox_payloads(fake_deps)
    assert len(payloads) == 2
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert "সময়ের মধ্যে শেষ হয়নি" in payloads[1]["text"]


async def test_missing_manifest_enqueues_honest_failure(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    fake_deps.queue = SpyingQueue()

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)

    await agent_tasks.run_agent_task(fake_deps, "12345", "একটি PDF বানাও")

    payloads = await _outbox_payloads(fake_deps)
    assert len(payloads) == 2
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert "ফলাফলের ফাইল পাওয়া যায়নি" in payloads[1]["text"]


async def test_nonzero_with_verified_partial_report_delivers_honest_partial(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    prompt = "১০টি জার্মান বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট তৈরি করো"
    slug = agent_tasks._task_slug("12345", prompt)
    report = tmp_path / "partial_research.md"
    report.write_text(
        "# Verified partial research\n\nSource: https://example.de\n", encoding="utf-8"
    )
    blocked = tmp_path / "blocked.html"
    blocked.write_bytes(b"")
    _write_manifest(
        results_dir,
        slug,
        [report, blocked],
        summary="The report is complete.",  # deliberately untrusted
        ok=False,
        status="partial",
        partial=True,
    )

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=1)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == [
        "text",
        "text",
        "document",
    ]
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    assert payloads[1]["text"].startswith(agent_tasks._PARTIAL_REPLY)
    assert "সংরক্ষিত অংশ" in payloads[1]["text"]
    assert "The report is complete" not in payloads[1]["text"]
    assert payloads[2]["path"] == str(report.resolve())
    assert "অসম্পূর্ণ" in payloads[2]["caption"]


async def test_nonzero_with_only_unrelated_html_stays_failure(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _, _, results_dir = _configure(monkeypatch, tmp_path)
    prompt = "১০টি জার্মান বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট তৈরি করো"
    slug = agent_tasks._task_slug("12345", prompt)
    wrong_page = tmp_path / "wrong.html"
    wrong_page.write_text("<html><body>Unrelated page</body></html>", encoding="utf-8")
    helper = tmp_path / "fetch.py"
    helper.write_text("print('fetch')\n", encoding="utf-8")
    _write_manifest(
        results_dir,
        slug,
        [wrong_page, helper],
        summary="I created the report.",
        ok=False,
        status="failed",
    )

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess(returncode=1)

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)

    payloads = await _outbox_payloads(fake_deps)
    assert [payload.get("type", "text") for payload in payloads] == ["text", "text"]
    assert payloads[0]["text"] == agent_tasks.TASK_ACK
    # 2026-12-22: failures explain the reason and offer the resume path
    # instead of the old bare "try again later".
    assert payloads[1]["text"] == agent_tasks._detailed_failure_reply("manifest_not_ok")
    assert "কারণ" in payloads[1]["text"]
    assert "চালিয়ে যাও" in payloads[1]["text"]


def _command_message(args: list[str]) -> tuple[Message, UnifiedMessage]:
    inbound = Message(conversation_id=uuid.uuid4(), direction="in", role="user")
    unified = UnifiedMessage(
        id="cmd:task",
        channel="telegram",
        channel_message_id="task-command",
        chat_id="12345",
        sender=Sender(channel_user_id="12345"),
        type="command",
        text="/task " + " ".join(args),
        command="task",
        command_args=args,
        received_at=datetime.now(UTC),
    )
    return inbound, unified


async def test_task_command_schedules_explicit_text_and_help_lists_usage(
    fake_deps, monkeypatch
) -> None:
    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(handlers, "agent_task_enabled", lambda deps: True)
    monkeypatch.setattr(
        handlers,
        "schedule_agent_task",
        lambda deps, chat_id, text: scheduled.append((chat_id, text)),
    )
    inbound, unified = _command_message(["আজকের", "খবর"])

    async with fake_deps.session_factory() as session:
        reply = await handlers._handle_command(fake_deps, session, inbound, unified)

    assert isinstance(reply, AgentTaskAcknowledgement)
    assert scheduled == [("12345", "আজকের খবর")]
    assert "/task <text>" in handlers._HELP


async def test_task_command_requires_text(fake_deps, monkeypatch) -> None:
    monkeypatch.setattr(handlers, "agent_task_enabled", lambda deps: True)
    inbound, unified = _command_message([])
    async with fake_deps.session_factory() as session:
        reply = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert reply == "ব্যবহার: /task <text>"


async def test_task_control_commands_show_status_and_cancel(fake_deps, monkeypatch) -> None:
    active = SimpleNamespace(slug="task-live", status="running", goal="demo task")
    snapshot = SimpleNamespace(
        status="running",
        progress=("started", "60 seconds"),
        artifacts=(),
        partial=False,
    )
    monkeypatch.setattr(handlers, "active_agent_tasks", lambda _chat: (active,))
    monkeypatch.setattr(
        handlers, "agent_task_status", lambda _deps, _chat, _slug: _async_value(snapshot)
    )
    monkeypatch.setattr(
        handlers, "cancel_agent_task", lambda _deps, _chat, _slug: _async_value(True)
    )
    monkeypatch.setattr(
        handlers, "pause_agent_task", lambda _deps, _chat, _slug: _async_value(True)
    )
    monkeypatch.setattr(
        handlers,
        "resume_agent_task",
        lambda _deps, _chat, _slug: _async_value(
            SimpleNamespace(status="scheduled", slug="task-resumed", reason="")
        ),
    )

    inbound, unified = _command_message([])
    unified.command = "tasks"
    unified.command_args = []
    async with fake_deps.session_factory() as session:
        listing = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert "task-live" in listing and "running" in listing

    inbound, unified = _command_message(["task-live"])
    unified.command = "taskstatus"
    async with fake_deps.session_factory() as session:
        status = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert "অবস্থা: running" in status
    assert "ধাপ: 2" in status

    inbound, unified = _command_message(["task-live"])
    unified.command = "taskcancel"
    async with fake_deps.session_factory() as session:
        cancelled = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert "বাতিলের অনুরোধ" in cancelled

    inbound, unified = _command_message(["task-live"])
    unified.command = "taskpause"
    async with fake_deps.session_factory() as session:
        paused = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert "সাময়িকভাবে থামানো" in paused

    inbound, unified = _command_message(["task-live"])
    unified.command = "taskresume"
    async with fake_deps.session_factory() as session:
        resumed = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert "task-resumed" in resumed


async def _async_value(value: Any) -> Any:
    return value


async def test_research_and_build_commands_schedule_background_work(fake_deps, monkeypatch) -> None:
    research: list[tuple[str, str, list[str]]] = []
    builds: list[tuple[str, str | None, str]] = []
    monkeypatch.setattr(
        handlers,
        "schedule_research",
        lambda _deps, chat, topic, urls: research.append((chat, topic, list(urls))),
    )
    monkeypatch.setattr(
        handlers,
        "schedule_build",
        lambda _deps, chat, project, text: builds.append((chat, project, text)),
    )

    inbound, unified = _command_message([])
    unified.command = "research"
    unified.text = "/research Germany tuition | https://a.example/x https://b.example/y"
    async with fake_deps.session_factory() as session:
        reply = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert isinstance(reply, AgentTaskAcknowledgement)
    assert research == [
        ("12345", "Germany tuition", ["https://a.example/x", "https://b.example/y"])
    ]

    inbound, unified = _command_message([])
    unified.command = "research"
    unified.text = "/research TU Darmstadt M.Sc. IT Security"
    async with fake_deps.session_factory() as session:
        reply = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert isinstance(reply, AgentTaskAcknowledgement)
    assert research[-1] == ("12345", "TU Darmstadt M.Sc. IT Security", [])

    inbound, unified = _command_message([])
    unified.command = "build"
    unified.text = "/build new a portfolio"
    async with fake_deps.session_factory() as session:
        reply = await handlers._handle_command(fake_deps, session, inbound, unified)
    assert isinstance(reply, AgentTaskAcknowledgement)
    assert builds == [("12345", None, "a portfolio")]


async def _run_delivery_with_artifacts(
    fake_deps,
    monkeypatch,
    tmp_path: Path,
    *,
    prompt: str,
    names: list[str],
) -> list[dict[str, Any]]:
    _configure(monkeypatch, tmp_path)
    files = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"synthetic artifact")
        files.append(path)
    slug = agent_tasks._task_slug("12345", prompt)
    _write_manifest(tmp_path / "results", slug, files)

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    fake_deps.queue = SpyingQueue()
    await agent_tasks.run_agent_task(fake_deps, "12345", prompt)
    payloads = await _outbox_payloads(fake_deps)
    return [payload for payload in payloads if payload.get("type") == "document"]


async def test_telegram_delivery_excludes_spreadsheet_helper_scripts_and_spec(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    documents = await _run_delivery_with_artifacts(
        fake_deps,
        monkeypatch,
        tmp_path,
        prompt="Create an Excel spreadsheet for my monthly expenses and send it to me.",
        names=[
            "monthly_expense_tracker.xlsx",
            "create_expense_tracker.py",
            "verify_final.py",
            "monthly_expenses_spec.json",
        ],
    )
    assert [Path(item["path"]).name for item in documents] == ["monthly_expense_tracker.xlsx"]


async def test_telegram_delivery_keeps_requested_code_files_and_filters_helper(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    documents = await _run_delivery_with_artifacts(
        fake_deps,
        monkeypatch,
        tmp_path,
        prompt=(
            "Create a Python CLI with expense_cli.py, test_expense_cli.py, and "
            "pytest_output.txt. Send me the files."
        ),
        names=[
            "expense_cli.py",
            "test_expense_cli.py",
            "pytest_output.txt",
            "verify.py",
        ],
    )
    assert [Path(item["path"]).name for item in documents] == [
        "expense_cli.py",
        "test_expense_cli.py",
        "pytest_output.txt",
    ]


async def test_telegram_delivery_keeps_website_assets_and_filters_helper(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    documents = await _run_delivery_with_artifacts(
        fake_deps,
        monkeypatch,
        tmp_path,
        prompt="Create a website with index.html, style.css, and script.js.",
        names=["index.html", "style.css", "script.js", "fetch_assets.py"],
    )
    assert [Path(item["path"]).name for item in documents] == [
        "index.html",
        "style.css",
        "script.js",
    ]


async def test_long_task_sends_one_informative_notice_not_timer_spam(
    fake_deps, monkeypatch
) -> None:
    """Stage-based notifications (2026-12-22): one bounded notice, no 60s spam."""
    sent: list[tuple[str, str]] = []

    async def fake_enqueue(_deps, _chat_id, entries):
        for payload, key in entries:
            sent.append((payload["text"], key))

    sleeps: list[float] = []
    real_sleep = agent_tasks.asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        assert len(sleeps) <= 31, "notice timer must stop after one interval"
        await real_sleep(0)

    monkeypatch.delenv("SAHAYAK_TASK_LONG_RUNNING_NOTICE_SECONDS", raising=False)
    monkeypatch.setattr(agent_tasks, "_enqueue_payloads", fake_enqueue)
    monkeypatch.setattr(agent_tasks.asyncio, "sleep", fake_sleep)

    await agent_tasks._send_progress_updates(
        fake_deps, "12345", "task-progress", timeout_seconds=3000
    )

    assert sum(sleeps) == 900.0
    assert len(sent) == 1
    text, key = sent[0]
    assert "কাজটি এখনো চলছে" in text and "15 মিনিট" in text
    assert key == "agent-task:task-progress:progress:long"


async def test_short_task_sends_no_timer_notices(fake_deps, monkeypatch) -> None:
    sent: list[tuple[str, str]] = []

    async def fake_enqueue(_deps, _chat_id, entries):
        for payload, key in entries:
            sent.append((payload["text"], key))

    monkeypatch.setattr(agent_tasks, "_enqueue_payloads", fake_enqueue)
    monkeypatch.delenv("SAHAYAK_TASK_LONG_RUNNING_NOTICE_SECONDS", raising=False)
    await agent_tasks._send_progress_updates(fake_deps, "12345", "task-short", timeout_seconds=600)
    assert sent == []


def _provider(provider_id: str = "provider-1", *, status: str = "active") -> ProviderConfig:
    provider = ProviderConfig(
        id=provider_id,
        name="Primary",
        provider_type="custom",
        base_url="https://api.example.com/v1",
        model_id="sample/model-1",
        auth_method="secret_ref",
        secret_id="vault://tests/provider-key",
        capabilities=("chat", "tools"),
        context_window=8192,
        max_output_tokens=1024,
        timeout_seconds=3.0,
        concurrency_limit=4,
        pricing=PricingMetadata(
            input_per_million_usd=0.2,
            output_per_million_usd=0.6,
            reviewed_by="owner",
            reviewed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
        status=status,  # type: ignore[arg-type]
        version=1,
        validated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    return ProviderConfig(
        id=provider.id,
        name=provider.name,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        model_id=provider.model_id,
        auth_method=provider.auth_method,
        secret_id=provider.secret_id,
        capabilities=provider.capabilities,
        context_window=provider.context_window,
        max_output_tokens=provider.max_output_tokens,
        timeout_seconds=provider.timeout_seconds,
        concurrency_limit=provider.concurrency_limit,
        pricing=provider.pricing,
        status=provider.status,
        fallback_priority=provider.fallback_priority,
        config_hash=canonical_config_hash(provider),
        version=provider.version,
        validated_at=provider.validated_at,
    )


class _Selector:
    def __init__(self, provider: ProviderConfig | None) -> None:
        self.provider = provider
        self.active_calls: list[str] = []
        self.snapshot_calls: list[tuple[str, int, str]] = []

    async def load_active_selection(self) -> str | None:
        return self.provider.id if self.provider is not None else None

    async def select_active(self, provider_id: str) -> ProviderConfig | None:
        self.active_calls.append(provider_id)
        return (
            self.provider if self.provider is not None and self.provider.id == provider_id else None
        )

    async def select_snapshot(
        self, *, provider_id: str, version: int, config_hash: str
    ) -> ProviderConfig | None:
        self.snapshot_calls.append((provider_id, version, config_hash))
        if self.provider is None or self.provider.id != provider_id:
            return None
        if self.provider.version != version or self.provider.config_hash != config_hash:
            return None
        return self.provider


async def _task_row(deps: Any, slug: str) -> Task | None:
    async with deps.session_factory() as session:
        task = await session.get(Task, slug)
    assert isinstance(task, Task) or task is None
    return task


async def test_accepted_task_persists_immutable_provider_snapshot_without_credentials(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    provider = _provider()
    fake_deps.provider_selector = _Selector(provider)
    fake_deps.queue = SpyingQueue()
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    slug = agent_tasks._task_slug("12345", _TASK_PROMPT)
    calls: list[dict[str, Any]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append({"args": args, "kwargs": kwargs})
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT, selection_id=provider.id)

    row = await _task_row(fake_deps, slug)
    assert row is not None
    assert row.provider_selection == {
        "schema": "sahayak.task-provider-selection.v1",
        "selection_id": provider.id,
        "provider_id": provider.id,
        "version": 1,
        "config_hash": provider.config_hash,
    }
    assert "vault://" not in json.dumps(row.provider_selection)
    assert "secret" not in json.dumps(row.provider_selection).lower()
    assert calls[0]["kwargs"]["env"]["SAHAYAK_TASK_SELECTION_ID"] == provider.id
    assert calls[0]["kwargs"]["env"]["SAHAYAK_TASK_PROVIDER_CONFIG_HASH"] == provider.config_hash
    assert "--selection-id" not in calls[0]["args"]


async def test_restart_reuses_persisted_snapshot_and_rejects_stale_provider(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    provider = _provider()
    fake_deps.provider_selector = _Selector(provider)
    fake_deps.queue = SpyingQueue()
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    slug = agent_tasks._task_slug("12345", _TASK_PROMPT)
    async with fake_deps.session_factory() as session:
        session.add(
            Task(
                id=slug,
                goal=_TASK_PROMPT,
                status="running",
                plan={},
                result={},
                error={},
                token_usage={},
                reply_channel="telegram",
                reply_chat_id="12345",
                provider_selection={
                    "schema": "sahayak.task-provider-selection.v1",
                    "selection_id": provider.id,
                    "provider_id": provider.id,
                    "version": 1,
                    "config_hash": provider.config_hash,
                },
            )
        )
        await session.commit()
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT, selection_id=provider.id)
    assert calls
    assert fake_deps.provider_selector.snapshot_calls == [(provider.id, 1, provider.config_hash)]

    # A changed provider version/hash must not silently replace the accepted snapshot.
    changed = _provider()
    changed = ProviderConfig(
        id=changed.id,
        name=changed.name,
        provider_type=changed.provider_type,
        base_url=changed.base_url,
        model_id=changed.model_id,
        auth_method=changed.auth_method,
        secret_id=changed.secret_id,
        capabilities=changed.capabilities,
        context_window=changed.context_window,
        max_output_tokens=changed.max_output_tokens,
        timeout_seconds=changed.timeout_seconds,
        concurrency_limit=changed.concurrency_limit,
        pricing=changed.pricing,
        status=changed.status,
        fallback_priority=changed.fallback_priority,
        config_hash=changed.config_hash,
        version=2,
        validated_at=changed.validated_at,
    )
    fake_deps.provider_selector = _Selector(changed)
    calls.clear()
    await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT, selection_id=provider.id)
    assert calls == []


async def test_revoked_provider_snapshot_is_rejected_before_subprocess(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    provider = _provider(status="revoked")
    fake_deps.provider_selector = _Selector(provider)
    fake_deps.queue = SpyingQueue()
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT, selection_id=provider.id)
    assert calls == []
    row = await _task_row(fake_deps, agent_tasks._task_slug("12345", _TASK_PROMPT))
    assert row is not None
    assert row.status == "failed"
    assert row.error == {"code": "task_failed", "detail": "provider_selection_rejected"}


async def test_fallback_provider_snapshot_remains_authorized_after_provider_switch(
    fake_deps, monkeypatch, tmp_path: Path
) -> None:
    _configure(monkeypatch, tmp_path)
    provider = _provider()
    fallback = ProviderConfig(
        id=provider.id,
        name=provider.name,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        model_id=provider.model_id,
        auth_method=provider.auth_method,
        secret_id=provider.secret_id,
        capabilities=provider.capabilities,
        context_window=provider.context_window,
        max_output_tokens=provider.max_output_tokens,
        timeout_seconds=provider.timeout_seconds,
        concurrency_limit=provider.concurrency_limit,
        pricing=provider.pricing,
        status="fallback",
        fallback_priority=provider.fallback_priority,
        config_hash=provider.config_hash,
        version=provider.version,
        validated_at=provider.validated_at,
    )
    fake_deps.provider_selector = _Selector(fallback)
    fake_deps.queue = SpyingQueue()
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    slug = agent_tasks._task_slug("12345", _TASK_PROMPT)
    async with fake_deps.session_factory() as session:
        session.add(
            Task(
                id=slug,
                goal=_TASK_PROMPT,
                status="running",
                plan={},
                result={},
                error={},
                token_usage={},
                reply_channel="telegram",
                reply_chat_id="12345",
                provider_selection={
                    "schema": "sahayak.task-provider-selection.v1",
                    "selection_id": provider.id,
                    "provider_id": provider.id,
                    "version": provider.version,
                    "config_hash": provider.config_hash,
                },
            )
        )
        await session.commit()
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> FakeProcess:
        calls.append(args)
        return FakeProcess()

    monkeypatch.setattr(agent_tasks.asyncio, "create_subprocess_exec", fake_exec)
    await agent_tasks.run_agent_task(fake_deps, "12345", _TASK_PROMPT, selection_id=provider.id)
    assert calls
    assert fake_deps.provider_selector.snapshot_calls == [
        (provider.id, provider.version, provider.config_hash)
    ]


def test_sandbox_control_file_is_owner_scoped_and_validated(tmp_path: Path) -> None:
    runner = tmp_path / "railway_sandbox_task_runner.py"
    runner.write_text("# fake\n", encoding="utf-8")
    token = tmp_path / "token.txt"
    token.write_text("synthetic-token", encoding="utf-8")
    config = AgentTaskConfig(
        runner=runner.resolve(), token_file=token, results_dir=tmp_path / "results"
    )
    assert agent_tasks._remote_worker_expected(config) is True
    control = agent_tasks._sandbox_control_path(config, "task-remote")
    control.parent.mkdir(parents=True)
    control.write_text('{"sandbox_id": "sbx-abc_123"}', encoding="utf-8")
    assert agent_tasks._read_sandbox_id(control) == "sbx-abc_123"
    control.write_text('{"sandbox_id": "../../etc/passwd"}', encoding="utf-8")
    assert agent_tasks._read_sandbox_id(control) is None
    control.write_text("not-json", encoding="utf-8")
    assert agent_tasks._read_sandbox_id(control) is None
