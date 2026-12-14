"""Mocked Hermes agent-task routing, subprocess, manifest, and secrecy tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from apps import agent_tasks
from apps.agent_tasks import AgentTaskAcknowledgement, AgentTaskConfig
from apps.worker import handlers
from core.channels.schema import Sender, UnifiedMessage
from core.db.models import Message, Outbox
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
) -> Path:
    task_dir = results_dir / slug
    task_dir.mkdir(parents=True)
    manifest = task_dir / "manifest.json"
    payload = {
        "ok": True,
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
    assert argv == (
        "py",
        str(runner.resolve()),
        "--custom-prompt",
        _TASK_PROMPT,
        "--task-slug",
        slug,
        "--results-dir",
        str(results_dir.resolve()),
        "--token-file",
        str(token_file),
        "--model",
        "sahayak-qwen37-flash",
        "--timeout",
        "900",
        "--ledger",
        str(ledger.resolve()),
    )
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
    assert argv[:2] == ("py", str(runner.resolve()))
    assert argv[argv.index("--token-file") + 1] == str(token_file)
    assert _TOKEN_CONTENT not in repr(calls)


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
    assert "সম্পন্ন করা যায়নি" in payloads[1]["text"]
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
