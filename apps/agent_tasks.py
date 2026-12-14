"""Owner-requested file-producing tasks executed by the Hermes acceptance runner.

The runner is an explicit, disabled-by-default subprocess boundary. Its token
file is passed by path only: Sahayak never opens, prints, or logs that file.
Completed artifacts reuse the durable text/document outbox delivery path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, Field, field_validator

from core.db.models import Outbox

if TYPE_CHECKING:
    from core.config import Settings
    from core.deps import Deps

log = structlog.get_logger("apps.agent_tasks")

TASK_ACK = "কাজটি শুরু করেছি — তৈরি হলে ফাইল পাঠিয়ে দেব।"
TASK_MODEL = "sahayak-qwen37-flash"
TASK_TIMEOUT_SECONDS = 15 * 60.0
_FAILURE_REPLY = "দুঃখিত, কাজটি সম্পন্ন করা যায়নি। পরে আবার চেষ্টা করুন।"
_TIMEOUT_REPLY = "কাজটি নির্ধারিত সময়ের মধ্যে শেষ হয়নি, তাই থামিয়ে দেওয়া হয়েছে।"
_MANIFEST_REPLY = "কাজটি শেষ হয়েছে, কিন্তু ফলাফলের ফাইল পাওয়া যায়নি।"
_REPO = Path(__file__).resolve().parents[1]
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


class AgentTaskAcknowledgement(str):
    """A reply persisted by the background task, not the normal event reply path."""


class AgentTaskError(Exception):
    """A runner failure whose details are safe to report without subprocess output."""


class AgentTaskTimeout(AgentTaskError):
    """The runner exceeded its bounded execution time."""


class ManifestArtifact(BaseModel):
    """One absolute host-path artifact declared by the external runner."""

    path: Path
    size: int = Field(ge=0)
    sha256: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("artifact path must be absolute")
        return value


class RunnerManifest(BaseModel):
    """The external runner's stable result contract."""

    ok: bool
    summary: str
    artifacts: list[ManifestArtifact]
    spend: dict[str, Any]


@dataclass(frozen=True)
class AgentTaskConfig:
    """Resolved subprocess configuration; a missing/invalid runner disables the feature."""

    runner: Path | None
    token_file: Path
    results_dir: Path
    timeout_seconds: float = TASK_TIMEOUT_SECONDS
    ledger: Path | None = None

    @property
    def enabled(self) -> bool:
        # ``from_env`` also clears runner for invalid explicit paths. Rechecking
        # here keeps directly constructed configs from bypassing the same gate.
        return (
            self.runner is not None
            and self.token_file.is_absolute()
            and self.token_file.is_file()
            and (self.ledger is None or (self.ledger.is_absolute() and self.ledger.is_file()))
        )

    @classmethod
    def from_env(cls, settings: Settings | None = None) -> AgentTaskConfig:
        """Read explicit environment overrides, then the application's settings."""

        def configured(name: str, fallback: str = "") -> str:
            value = os.environ.get(name)
            if value is not None:
                return value.strip()
            if settings is None:
                return fallback
            return str(getattr(settings, name.lower(), fallback)).strip()

        raw_runner = configured("SAHAYAK_ACCEPTANCE_RUNNER")
        runner: Path | None = None
        if raw_runner:
            candidate = Path(raw_runner).expanduser()
            if candidate.is_absolute() and candidate.is_file():
                runner = candidate.resolve()

        raw_results = configured("SAHAYAK_TASK_RESULTS_DIR", "data/agent-tasks")
        results_dir = _absolute(Path(raw_results or "data/agent-tasks").expanduser())
        raw_token_file = configured("SAHAYAK_BRIDGE_TOKEN_FILE")
        token_file = Path("")
        token_valid = False
        if raw_token_file:
            candidate = Path(raw_token_file).expanduser()
            if candidate.is_absolute() and candidate.is_file():
                token_file = candidate.resolve()
                token_valid = True

        raw_ledger = configured("SAHAYAK_TASK_LEDGER")
        ledger: Path | None = None
        ledger_valid = True
        if raw_ledger:
            ledger_valid = False
            candidate = Path(raw_ledger).expanduser()
            if (
                candidate.is_absolute()
                and candidate.suffix.lower() == ".json"
                and candidate.is_file()
            ):
                ledger = candidate.resolve()
                ledger_valid = True
        if not token_valid or not ledger_valid:
            runner = None
        return cls(runner=runner, token_file=token_file, results_dir=results_dir, ledger=ledger)


def _absolute(path: Path) -> Path:
    return (path if path.is_absolute() else _REPO / path).resolve()


def agent_task_enabled(deps: Deps) -> bool:
    """Return whether the explicitly configured runner is an existing absolute file."""

    return AgentTaskConfig.from_env(deps.settings).enabled


def _task_slug(chat_id: str, user_text: str, *, timestamp: float | None = None) -> str:
    """Build a stable short task slug from the owner, prompt, and one-minute bucket."""

    now = time.time() if timestamp is None else timestamp
    bucket = int(now // 60)
    digest = hashlib.sha256(f"{chat_id}\0{user_text}\0{bucket}".encode()).hexdigest()[:16]
    return f"task-{digest}"


def schedule_agent_task(deps: Deps, chat_id: str, user_text: str) -> asyncio.Task[None]:
    """Keep a strong reference to background work so the poller can return immediately."""

    task = asyncio.create_task(
        run_agent_task(deps, chat_id, user_text),
        name=f"sahayak-agent-{_task_slug(chat_id, user_text)}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_task_done)
    return task


def _task_done(task: asyncio.Task[None]) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("agent_task.background_failed", error=type(exc).__name__)


async def run_agent_task(deps: Deps, chat_id: str, user_text: str) -> None:
    """Run one owner task and enqueue its acknowledgment, summary, and documents."""

    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        log.info("agent_task.disabled", reason="configuration_unavailable")
        return
    slug = _task_slug(chat_id, user_text)
    try:
        # This is deliberately the first durable action. The handler returns the
        # same text synchronously but skips its own outbox insertion for this type.
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": TASK_ACK}, f"agent-task:{slug}:ack")],
        )
        await _run_subprocess(config, slug, user_text)
        manifest_path = config.results_dir / slug / "manifest.json"
        try:
            manifest = await asyncio.to_thread(_read_manifest, manifest_path)
        except (OSError, ValueError) as exc:
            log.warning(
                "agent_task.manifest_unavailable",
                task_slug=slug,
                error=type(exc).__name__,
            )
            await _enqueue_failure(deps, chat_id, slug, _MANIFEST_REPLY)
            return
        if not manifest.ok:
            log.warning("agent_task.manifest_not_ok", task_slug=slug)
            await _enqueue_failure(deps, chat_id, slug, _FAILURE_REPLY)
            return

        summary = manifest.summary.strip() or "কাজটি সম্পন্ন হয়েছে।"
        entries: list[tuple[dict[str, Any], str]] = [
            ({"text": summary}, f"agent-task:{slug}:summary")
        ]
        for index, artifact in enumerate(manifest.artifacts):
            caption = f"আপনার তৈরি ফাইল: {artifact.path.name[:120]}"
            entries.append(
                (
                    {"type": "document", "path": str(artifact.path), "caption": caption},
                    f"agent-task:{slug}:artifact:{index}",
                )
            )
        await _enqueue_payloads(deps, chat_id, entries)
        log.info("agent_task.completed", task_slug=slug, artifacts=len(manifest.artifacts))
    except AgentTaskTimeout:
        log.warning("agent_task.timeout", task_slug=slug)
        await _enqueue_failure(deps, chat_id, slug, _TIMEOUT_REPLY)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Subprocess stdout/stderr may contain sensitive material and is never logged.
        log.warning("agent_task.failed", task_slug=slug, error=type(exc).__name__)
        await _enqueue_failure(deps, chat_id, slug, _FAILURE_REPLY)


async def _run_subprocess(config: AgentTaskConfig, slug: str, user_text: str) -> None:
    """Invoke the py launcher with bounded runtime and no inherited standard input."""

    if not config.enabled:
        raise AgentTaskError("agent task configuration is unavailable")
    assert config.runner is not None  # narrowed by config.enabled
    args = [
        str(config.runner),
        "--custom-prompt",
        user_text,
        "--task-slug",
        slug,
        "--results-dir",
        str(config.results_dir),
        "--token-file",
        str(config.token_file),
        "--model",
        TASK_MODEL,
        "--timeout",
        str(int(config.timeout_seconds)),
    ]
    if config.ledger is not None:
        args.extend(("--ledger", str(config.ledger)))
    options: dict[str, Any] = {
        "cwd": str(config.runner.parent),
        "stdin": subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = await asyncio.create_subprocess_exec("py", *args, **options)
    try:
        # Output is intentionally discarded, not logged: the runner owns its own
        # diagnostics and could otherwise expose sensitive provider responses.
        await asyncio.wait_for(process.communicate(), timeout=config.timeout_seconds)
    except TimeoutError as exc:
        await _kill_process_tree(process)
        raise AgentTaskTimeout("acceptance runner timed out") from exc
    except asyncio.CancelledError:
        await _kill_process_tree(process)
        raise
    except Exception:
        await _kill_process_tree(process)
        raise
    if process.returncode != 0:
        raise AgentTaskError(f"acceptance runner exited with status {process.returncode}")


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """Kill the runner and its descendants, then reap the direct child."""

    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=10.0)
        else:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            try:
                if killpg is not None and sigkill is not None:
                    killpg(process.pid, sigkill)
                else:
                    process.kill()
            except OSError:
                process.kill()
    except Exception as exc:
        log.warning("agent_task.tree_kill_failed", error=type(exc).__name__)
        process.kill()
    try:
        await asyncio.wait_for(process.wait(), timeout=10.0)
    except TimeoutError:
        process.kill()
        await process.wait()


def _read_manifest(path: Path) -> RunnerManifest:
    """Read and validate a manifest off the event loop (never the token file)."""

    return RunnerManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))


async def _enqueue_failure(deps: Deps, chat_id: str, slug: str, text: str) -> None:
    try:
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": text}, f"agent-task:{slug}:failure")],
        )
    except Exception as exc:
        log.error("agent_task.failure_notice_failed", task_slug=slug, error=type(exc).__name__)


async def _enqueue_payloads(
    deps: Deps,
    chat_id: str,
    entries: list[tuple[dict[str, Any], str]],
) -> None:
    """Commit durable outbox rows before asking the normal dispatcher to send them."""

    async with deps.session_factory() as session:
        for payload, dedupe_key in entries:
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id=chat_id,
                    payload=payload,
                    dedupe_key=dedupe_key,
                )
            )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")
