"""Long-running task execution with progress updates, artifacts and failure recovery.

The Telegram bot receives a task (a natural-language description) and executes
it asynchronously through the SAME reply pipeline a normal chat turn uses
(``handlers._chat_reply``), while keeping the user informed:

    TaskRunner.run / submit
      -> in-memory TaskRecord (pending -> running -> completed/failed/cancelled)
      -> progress updates: caller callback + durable Outbox -> Telegram message
      -> handlers._chat_reply(deps, inbound, UnifiedMessage)   # no inference in fake mode
      -> file artifacts delivered as Telegram documents through the outbox
      -> final reply stored as an outbound Message + Outbox row
      -> failures: honest error message via outbox, status = failed
      -> cancellation: task cancelled, cancellation notice via outbox

The outbox (``core.gateway.outbox``) remains the single delivery path: every
user-visible update is first written as an ``Outbox`` row, then dispatched with
the existing claim-based dispatcher. Progress/artifact messages are not written
into conversation history; the final reply is, because it is an assistant turn.

Live Telegram task-command routing is intentionally NOT included here (this
module is added alongside the existing pipeline without modifying it). Routing
a task command/callback to ``submit``/``cancel`` and registering a queue job in
LITE/worker mode remain integration hooks; artifact documents use the existing
outbox dispatcher.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import shutil
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.worker import handlers
from core.channels.schema import Sender, UnifiedMessage
from core.db.models import Conversation, Message, Outbox
from core.gateway import inbox

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.task_runner")

TaskStatus = Literal["pending", "running", "completed", "failed", "cancelled"]
ProgressCallback = Callable[[str], Awaitable[None] | None]

TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset({"completed", "failed", "cancelled"})

#: Stage updates sent through the progress callback AND the Telegram outbox.
PROGRESS_STARTED = "কাজ শুরু হয়েছে।"
PROGRESS_DELIVERING = "কাজ সম্পন্ন হয়েছে, ফলাফল পাঠানো হচ্ছে।"
PROGRESS_CANCELLED = "কাজটি বাতিল করা হয়েছে।"

#: Reuse the worker's honest generic failure notice (never a traceback).
ERROR_REPLY = handlers._ERROR_REPLY


def _utcnow() -> datetime:
    """Naive UTC, matching the database timestamp convention in this repo."""
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(slots=True)
class Artifact:
    """A deliverable produced by a task: either a local file path or text content."""

    name: str
    content: str | None = None
    path: Path | None = None
    caption: str | None = None

    def __post_init__(self) -> None:
        if self.content is None and self.path is None:
            raise ValueError("artifact requires either content or path")
        if self.content is not None and self.path is not None:
            raise ValueError("artifact accepts content or path, not both")
        if self.path is not None and not isinstance(self.path, Path):
            self.path = Path(self.path)
        if not self.name:
            self.name = self.path.name if self.path is not None else "artifact"

    @classmethod
    def from_path(
        cls, path: str | Path, *, name: str | None = None, caption: str | None = None
    ) -> Artifact:
        """An artifact backed by a local file or directory, sent as a document."""
        resolved = Path(path)
        return cls(name=name or resolved.name, path=resolved, caption=caption)

    @classmethod
    def from_content(cls, name: str, content: str, *, caption: str | None = None) -> Artifact:
        """An artifact whose text content is delivered verbatim in the message."""
        return cls(name=name, content=content, caption=caption)

    def render(self) -> str:
        """Render the Telegram message body for this artifact.

        A content artifact carries its content; a path artifact carries the
        path (and size) and fails honestly if the file does not exist.
        """
        lines = [f"Artifact: {self.name}"]
        if self.caption:
            lines.append(self.caption)
        if self.path is not None:
            if not self.path.exists():
                raise FileNotFoundError(f"artifact file not found: {self.path}")
            lines.append(f"Path: {self.path}")
            if self.path.is_file():
                lines.append(f"Size: {self.path.stat().st_size} bytes")
            return "\n".join(lines)
        lines.append(self.content if self.content is not None else "")
        return "\n".join(lines)


def _zip_directory(directory: Path) -> Path:
    """Zip a directory into the temp folder using a stable, collision-resistant name."""
    digest = hashlib.sha256(str(directory).encode("utf-8")).hexdigest()[:16]
    label = directory.name[:64].rstrip(". ") or "artifact"
    archive = Path(tempfile.gettempdir()).resolve() / f"sahayak-{label}-{digest}.zip"
    shutil.make_archive(str(archive.with_suffix("")), "zip", root_dir=directory)
    return archive


def _document_path(artifact: Artifact) -> Path:
    """Resolve a path artifact, archiving directories before outbox enqueue."""
    if artifact.path is None:  # pragma: no cover - guarded by the caller
        raise ValueError("document artifact requires a path")
    source = artifact.path.expanduser().resolve(strict=True)
    if source.is_dir():
        return _zip_directory(source)
    if not source.is_file():
        raise ValueError(f"artifact path is not a file: {source}")
    return source


@dataclass(slots=True)
class TaskRecord:
    """In-memory task state; the single source of truth for one TaskRunner."""

    id: str
    description: str
    chat_id: str
    created_at: datetime
    status: TaskStatus = "pending"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: str | None = None
    error: str | None = None
    progress: list[str] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    progress_callback: ProgressCallback | None = field(default=None, repr=False)
    cancel_requested: bool = False
    _task: asyncio.Task[None] | None = field(default=None, repr=False)
    _done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


@dataclass(slots=True)
class TaskResult:
    """Immutable snapshot returned by ``TaskRunner.run``."""

    task_id: str
    status: TaskStatus
    result: str | None
    error: str | None
    progress: list[str]
    artifacts: list[Artifact]


class TaskRunner:
    """Execute tasks through the existing chat pipeline and report via outbox."""

    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._tasks: dict[str, TaskRecord] = {}

    # ── public API ─────────────────────────────────────────────────────────
    async def run(
        self,
        description: str,
        *,
        chat_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
        artifacts: Sequence[Artifact] = (),
    ) -> TaskResult:
        """Run a task to completion and return its final snapshot.

        ``chat_id`` defaults to the configured owner Telegram id. The task is
        tracked in memory and can be cancelled from another coroutine via
        :meth:`cancel` while it runs.
        """
        record = self._create_record(
            description,
            chat_id=chat_id,
            progress_callback=progress_callback,
            artifacts=artifacts,
        )
        self._start_task(record)
        task = record._task
        if task is None:  # pragma: no cover - _start_task always sets it
            raise RuntimeError("task did not start")
        try:
            await task
        except asyncio.CancelledError:
            # A runner-level cancellation of a still-queued task cancels the
            # underlying asyncio task before _run_record executes; that is a
            # normal cancelled outcome, not a caller cancellation.
            if not (record.cancel_requested and record.status == "cancelled"):
                raise
        return self._result_for(record)

    async def submit(
        self,
        description: str,
        *,
        chat_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
        artifacts: Sequence[Artifact] = (),
    ) -> str:
        """Start a task in the background; returns its task id immediately."""
        record = self._create_record(
            description,
            chat_id=chat_id,
            progress_callback=progress_callback,
            artifacts=artifacts,
        )
        self._start_task(record)
        return record.id

    def get_task(self, task_id: str) -> TaskRecord | None:
        """Return the live in-memory record for ``task_id`` (or None)."""
        return self._tasks.get(task_id)

    def list_tasks(self) -> list[TaskRecord]:
        """Return all task records created by this runner."""
        return list(self._tasks.values())

    async def wait(self, task_id: str) -> TaskRecord | None:
        """Wait until ``task_id`` reaches a terminal state; returns its record."""
        record = self._tasks.get(task_id)
        if record is None:
            return None
        await record._done.wait()
        return record

    async def cancel(self, task_id: str) -> bool:
        """Request cancellation; returns True when the task was still active.

        A queued task is cancelled immediately. A running task is interrupted
        at its next await point and its cancellation notice is written to the
        outbox before this method returns (unless called from the task itself,
        e.g. inside a progress callback, in which case cancellation lands at
        the next await point).
        """
        record = self._tasks.get(task_id)
        if record is None or record.status in TERMINAL_STATUSES:
            return False
        record.cancel_requested = True
        task = record._task
        if record.status == "pending":
            record.status = "cancelled"
            record.finished_at = _utcnow()
            if task is not None and not task.done():
                task.cancel()
            await self._send_cancel_notice(record)
            record._done.set()
            return True
        if task is None:
            await self._handle_cancelled(record)
            record._done.set()
            return True
        if task.done():
            await self._handle_cancelled(record)
            record._done.set()
            return True
        running: asyncio.Task[None] = task
        if running is asyncio.current_task():
            running.cancel()
            return True
        running.cancel()
        await record._done.wait()
        return True

    # ── internals ──────────────────────────────────────────────────────────
    def _create_record(
        self,
        description: str,
        *,
        chat_id: str | None,
        progress_callback: ProgressCallback | None,
        artifacts: Sequence[Artifact],
    ) -> TaskRecord:
        text = description.strip()
        if not text:
            raise ValueError("task description must not be empty")
        selected_chat = chat_id if chat_id is not None else self.deps.settings.owner_telegram_id
        resolved_chat = (selected_chat or "").strip()
        if not resolved_chat:
            raise ValueError("chat_id is required (owner_telegram_id is not configured)")
        artifact_list: list[Artifact] = []
        for item in artifacts:
            if not isinstance(item, Artifact):
                raise TypeError("artifacts must be Artifact instances")
            artifact_list.append(item)
        record = TaskRecord(
            id=f"tsk_{uuid.uuid4().hex[:16]}",
            description=text,
            chat_id=resolved_chat,
            created_at=_utcnow(),
            progress_callback=progress_callback,
            artifacts=artifact_list,
        )
        self._tasks[record.id] = record
        return record

    def _start_task(self, record: TaskRecord) -> None:
        task: asyncio.Task[None] = asyncio.create_task(
            self._run_record(record), name=f"sahayak-task-{record.id}"
        )
        record._task = task
        task.add_done_callback(partial(_on_task_done, record))

    async def _run_record(self, record: TaskRecord) -> None:
        try:
            if record.status != "pending":
                return
            record.status = "running"
            record.started_at = _utcnow()
            await self._emit_progress(record, PROGRESS_STARTED)
            self._check_cancelled(record)

            inbound, conversation_id = await self._prepare_inbound(record)
            unified = UnifiedMessage(
                id=f"task:{record.id}",
                channel="telegram",
                channel_message_id=f"task:{record.id}",
                chat_id=record.chat_id,
                sender=Sender(channel_user_id=record.chat_id),
                type="text",
                text=record.description,
                received_at=datetime.now(UTC),
            )

            reply = await handlers._chat_reply(self.deps, inbound, unified)
            self._check_cancelled(record)
            await self._emit_progress(record, PROGRESS_DELIVERING)
            await self._deliver_artifacts(record)
            self._check_cancelled(record)
            await self._deliver_result(record, reply, conversation_id)
            record.result = reply
            record.status = "completed"
            record.finished_at = _utcnow()
        except asyncio.CancelledError:
            await self._handle_cancelled(record)
            if not record.cancel_requested:
                raise
        except Exception as exc:
            if record.cancel_requested:
                await self._handle_cancelled(record)
            else:
                log.exception(
                    "task_runner.failed",
                    task_id=record.id,
                    error=type(exc).__name__,
                )
                await self._handle_failure(record, exc)
        finally:
            if record.status not in TERMINAL_STATUSES:
                record.status = "failed"
                record.finished_at = _utcnow()
                record.error = record.error or "task terminated unexpectedly"
            record._done.set()

    async def _prepare_inbound(self, record: TaskRecord) -> tuple[Message, uuid.UUID]:
        """Persist the task description as a normal inbound user message."""
        async with self.deps.session_factory() as session:
            conversation = await session.scalar(
                select(Conversation).where(
                    Conversation.channel == "telegram",
                    Conversation.chat_id == record.chat_id,
                )
            )
            identity = await self.deps.auth.resolve_allowed_identity(
                session, "telegram", record.chat_id
            )
            if conversation is None:
                conversation = Conversation(
                    channel="telegram",
                    chat_id=record.chat_id,
                    user_id=identity.user_id if identity is not None else None,
                )
                session.add(conversation)
                await session.flush()
            elif conversation.user_id is None and identity is not None:
                conversation.user_id = identity.user_id
            inbound = Message(
                conversation_id=conversation.id,
                direction="in",
                role="user",
                text=record.description,
                content={"text": record.description},
                channel_message_id=f"task:{record.id}",
            )
            session.add(inbound)
            await session.flush()
            inbound_id = inbound.id
            conversation_id = conversation.id
            await session.commit()
            ref = await session.get(Message, inbound_id)
        if ref is None:  # pragma: no cover - just committed in this session
            raise RuntimeError("inbound task message disappeared")
        return ref, conversation_id

    async def _emit_progress(self, record: TaskRecord, text: str) -> None:
        record.progress.append(text)
        await self._notify_progress(record, text)
        index = len(record.progress) - 1
        try:
            await self._deliver_text(record, text, kind=f"progress:{index}")
        except Exception:
            # A progress delivery hiccup must not abort the task itself; the
            # outbox dispatcher retries undelivered rows.
            log.warning(
                "task_runner.progress_delivery_failed",
                task_id=record.id,
                index=index,
                exc_info=True,
            )

    async def _notify_progress(self, record: TaskRecord, text: str) -> None:
        callback = record.progress_callback
        if callback is None:
            return
        try:
            outcome: Any = callback(text)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:
            log.warning(
                "task_runner.progress_callback_failed",
                task_id=record.id,
                exc_info=True,
            )

    async def _deliver_artifacts(self, record: TaskRecord) -> None:
        for index, artifact in enumerate(record.artifacts):
            self._check_cancelled(record)
            kind = f"artifact:{index}"
            if artifact.path is not None:
                path = await asyncio.to_thread(_document_path, artifact)
                await self._deliver_document(
                    record,
                    path,
                    caption=artifact.caption or artifact.name,
                    kind=kind,
                )
            else:
                # Text-only artifacts have no file to upload; retain their existing message.
                await self._deliver_text(record, artifact.render(), kind=kind)

    async def _deliver_result(
        self, record: TaskRecord, reply: str, conversation_id: uuid.UUID
    ) -> None:
        await self._deliver_text(
            record,
            reply,
            kind="result",
            conversation_id=conversation_id,
            store_history=True,
        )

    async def _deliver_document(
        self,
        record: TaskRecord,
        path: Path,
        *,
        caption: str | None,
        kind: str,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "document",
            "path": str(path),
            "caption": caption,
        }
        await self._deliver_payload(record, payload, kind=kind)

    async def _deliver_text(
        self,
        record: TaskRecord,
        text: str,
        *,
        kind: str,
        conversation_id: uuid.UUID | None = None,
        store_history: bool = False,
    ) -> None:
        history = (conversation_id, text) if store_history and conversation_id is not None else None
        await self._deliver_payload(record, {"text": text}, kind=kind, history=history)

    async def _deliver_payload(
        self,
        record: TaskRecord,
        payload: dict[str, Any],
        *,
        kind: str,
        history: tuple[uuid.UUID, str] | None = None,
    ) -> None:
        async with self.deps.session_factory() as session:
            if history is not None:
                conversation_id, text = history
                outbound = await inbox.insert_outbound_message(session, conversation_id, text, None)
                payload["_message_id"] = outbound.id
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id=record.chat_id,
                    payload=payload,
                    dedupe_key=f"task:{record.id}:{kind}",
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                log.info("task_runner.outbox_duplicate_skipped", task_id=record.id, kind=kind)
                await session.rollback()
                return
        try:
            await handlers.dispatch_outbox(self.deps)
        except Exception:
            # The row is durable; the regular dispatcher loop will retry it.
            log.warning(
                "task_runner.outbox_dispatch_failed",
                task_id=record.id,
                kind=kind,
                exc_info=True,
            )

    async def _handle_failure(self, record: TaskRecord, exc: BaseException) -> None:
        if record.status in TERMINAL_STATUSES:
            return
        record.status = "failed"
        record.finished_at = _utcnow()
        record.error = f"{type(exc).__name__}: {exc}"
        try:
            await self._deliver_text(record, ERROR_REPLY, kind="error")
        except Exception:
            log.warning(
                "task_runner.error_notice_failed",
                task_id=record.id,
                exc_info=True,
            )

    async def _handle_cancelled(self, record: TaskRecord) -> None:
        if record.status in TERMINAL_STATUSES:
            return
        record.status = "cancelled"
        record.finished_at = _utcnow()
        log.info("task_runner.cancelled", task_id=record.id)
        await self._send_cancel_notice(record)

    async def _send_cancel_notice(self, record: TaskRecord) -> None:
        try:
            await self._deliver_text(record, PROGRESS_CANCELLED, kind="cancelled")
        except Exception:
            log.warning(
                "task_runner.cancel_notice_failed",
                task_id=record.id,
                exc_info=True,
            )

    @staticmethod
    def _check_cancelled(record: TaskRecord) -> None:
        if record.cancel_requested or record.status == "cancelled":
            raise asyncio.CancelledError()

    @staticmethod
    def _result_for(record: TaskRecord) -> TaskResult:
        return TaskResult(
            task_id=record.id,
            status=record.status,
            result=record.result,
            error=record.error,
            progress=list(record.progress),
            artifacts=list(record.artifacts),
        )


def _on_task_done(record: TaskRecord, task: asyncio.Task[None]) -> None:
    """Safety net for tasks cancelled before ``_run_record`` could run."""
    if task.cancelled():
        if record.status not in TERMINAL_STATUSES:
            record.status = "cancelled"
            record.finished_at = _utcnow()
            record._done.set()
        return
    exc = task.exception()
    if exc is not None and record.status not in TERMINAL_STATUSES:
        record.status = "failed"
        record.finished_at = _utcnow()
        record.error = f"{type(exc).__name__}: {exc}"
        record._done.set()
        log.error("task_runner.task_crashed", task_id=record.id, error=type(exc).__name__)


__all__ = [
    "ERROR_REPLY",
    "PROGRESS_CANCELLED",
    "PROGRESS_DELIVERING",
    "PROGRESS_STARTED",
    "Artifact",
    "ProgressCallback",
    "TaskRecord",
    "TaskResult",
    "TaskRunner",
    "TaskStatus",
]
