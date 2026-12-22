"""Durable Phase 7A task records on the existing ``tasks`` table.

The current agent-task flow is durable at the outbox boundary but keeps its
run state only in memory. This module adds an owner-scoped, restart-readable
record without introducing a second database or a new migration: it uses
``core.db.models.Task`` and stores the evolving runtime state in the existing
JSON ``plan`` and ``result`` columns.

The functions are intentionally small and side-effect bounded. Callers may
treat them as best-effort telemetry; ``fail_open`` wrappers log and continue so
a record-write problem can never turn a completed task into a false failure.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from core.db.models import Setting, Task

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.task_records")

TASK_SCHEMA = "sahayak.phase07.task.v1"
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


class ArtifactLike(Protocol):
    path: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    """Read-only view used by status/control handlers and tests."""

    task_id: str
    chat_id: str | None
    goal: str
    status: str
    progress: tuple[str, ...]
    partial: bool
    artifacts: tuple[dict[str, Any], ...]
    error: str | None
    cancel_requested: bool
    checkpoint: str | None = None
    paused: bool = False
    # Durable recovery bookkeeping (incident 2026-12-22): how many automatic
    # continuations this task chain already consumed, and which artifact hashes
    # were inherited from the parent attempt (already delivered once).
    continuation_depth: int = 0
    inherited_hashes: frozenset[str] = frozenset()
    # Stage/checkpoint progress (2026-12-22 context architecture): the
    # worker's own state/progress.json summary stored on the task record.
    stage_signature: str = ""
    stages_done: tuple[str, ...] = ()
    stages_pending: tuple[str, ...] = ()
    sources_count: int = 0
    inherited_stage_signature: str = ""
    inherited_stages_done: tuple[str, ...] = ()
    # Cumulative verified artifacts across the whole continuation chain
    # (every earlier attempt's delivered files + this attempt's artifacts).
    chain_inventory: tuple[dict[str, Any], ...] = ()


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _artifact_dict(artifact: ArtifactLike | dict[str, Any]) -> dict[str, Any]:
    if isinstance(artifact, dict):
        raw_path = artifact.get("path")
        return {
            # Keep the caller's path spelling: resumed workspace paths are
            # POSIX (/workspace/...), which Path() would rewrite on Windows.
            "path": raw_path if isinstance(raw_path, str) and raw_path else None,
            "size": int(artifact.get("size") or 0),
            "sha256": str(artifact.get("sha256") or ""),
            "verified": bool(artifact.get("verified", True)),
        }
    return {
        "path": str(artifact.path),
        "size": int(artifact.size),
        "sha256": str(artifact.sha256),
        "verified": True,
    }


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _progress_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _new_plan(goal: str, project_id: str | None) -> dict[str, Any]:
    return {
        "schema": TASK_SCHEMA,
        "goal": goal[:8000],
        "project_id": project_id,
        "progress": [],
        "checkpoint": None,
        "cancel_requested": False,
        "created_at": _iso(_utcnow()),
    }


async def create_or_touch(
    deps: Deps,
    task_id: str,
    chat_id: str,
    goal: str,
    *,
    project_id: str | None = None,
) -> None:
    """Create a running task record, or reopen an existing non-terminal one."""
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            task = Task(
                id=task_id,
                goal=goal[:8000],
                status="running",
                plan=_new_plan(goal, project_id),
                result={"schema": TASK_SCHEMA, "partial": False},
                error={},
                token_usage={},
                reply_channel="telegram",
                reply_chat_id=chat_id,
                started_at=_utcnow(),
            )
            session.add(task)
        else:
            plan = _as_dict(task.plan)
            plan.setdefault("schema", TASK_SCHEMA)
            plan.setdefault("goal", goal[:8000])
            plan.setdefault("progress", [])
            plan.setdefault("cancel_requested", False)
            plan["project_id"] = project_id or plan.get("project_id")
            task.plan = plan
            task.status = "running"
            task.started_at = task.started_at or _utcnow()
            task.finished_at = None
            task.error = None
        await session.commit()


async def append_progress(deps: Deps, task_id: str, text: str) -> None:
    """Append one bounded progress item; never overwrite earlier progress."""
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        plan = _as_dict(task.plan)
        progress = _progress_list(plan.get("progress"))
        progress.append(
            {
                "at": _iso(_utcnow()),
                "text": text.strip()[:2000],
                "sequence": len(progress) + 1,
            }
        )
        plan["progress"] = progress[-40:]
        task.plan = plan
        await session.commit()


def _checkpoint_meta(path: Path, sha256: str | None) -> tuple[Path, str | None]:
    resolved = path.resolve(strict=False)
    digest = sha256
    if digest is None and resolved.is_file():
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    return resolved, digest


async def set_checkpoint(
    deps: Deps, task_id: str, path: Path, *, sha256: str | None = None
) -> None:
    """Record the last durable checkpoint without copying the artifact."""
    resolved, digest = await asyncio.to_thread(_checkpoint_meta, path, sha256)
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        plan = _as_dict(task.plan)
        plan["checkpoint"] = {
            "path": str(resolved),
            "sha256": digest,
            "at": _iso(_utcnow()),
        }
        task.plan = plan
        await session.commit()


async def mark_succeeded(
    deps: Deps,
    task_id: str,
    summary: str,
    artifacts: Sequence[ArtifactLike | dict[str, Any]] = (),
    *,
    completion: dict[str, Any] | None = None,
) -> None:
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "partial": False,
                "partial_reason": None,
                "summary": summary.strip()[:12000],
                "artifacts": [_artifact_dict(item) for item in artifacts],
                "finished_at": _iso(_utcnow()),
            }
        )
        if completion is not None:
            result["completion"] = completion
        task.result = result
        task.status = "succeeded"
        task.finished_at = _utcnow()
        task.error = None
        await session.commit()


async def mark_partial(
    deps: Deps,
    task_id: str,
    artifacts: Sequence[ArtifactLike | dict[str, Any]],
    reason: str,
    *,
    summary: str = "কাজটি সম্পূর্ণ হয়নি; যাচাইকৃত অংশ সংরক্ষণ করা হয়েছে।",
    completion: dict[str, Any] | None = None,
) -> None:
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "partial": True,
                "partial_reason": reason.strip()[:1000],
                "summary": summary.strip()[:12000],
                "artifacts": [_artifact_dict(item) for item in artifacts],
                "finished_at": _iso(_utcnow()),
            }
        )
        if completion is not None:
            result["completion"] = completion
        task.result = result
        task.status = "failed"
        task.finished_at = _utcnow()
        await session.commit()


async def mark_awaiting_input(deps: Deps, task_id: str, questions: Sequence[str]) -> None:
    """Record a clean worker run that ended by asking the owner questions.

    The task is neither failed nor succeeded: it waits for the owner's
    answers, which arrive as natural chat and resume the original goal
    through the pending-clarification machinery (apps.clarifications).
    """

    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "awaiting_input": True,
                "questions": [str(question).strip()[:400] for question in questions],
                "awaiting_since": _iso(_utcnow()),
            }
        )
        task.result = result
        task.status = "awaiting_input"
        await session.commit()


async def mark_failed(deps: Deps, task_id: str, error: str) -> None:
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "partial": bool(result.get("partial", False)),
                "finished_at": _iso(_utcnow()),
            }
        )
        task.result = result
        task.status = "failed"
        task.finished_at = _utcnow()
        task.error = {"code": "task_failed", "detail": error.strip()[:1000]}
        await session.commit()


async def record_task_state(deps: Deps, task_id: str, state: dict[str, Any]) -> None:
    """Store a bounded snapshot of the worker's stage/checkpoint progress."""

    compact = {
        "stages": [
            {
                "id": str(item.get("id") or "")[:60],
                "status": str(item.get("status") or "")[:20],
                "summary": str(item.get("summary") or "")[:240],
            }
            for item in (state.get("stages") or [])[:20]
            if isinstance(item, dict)
        ],
        "stages_done": [str(item)[:60] for item in (state.get("stages_done") or [])[:20]],
        "stages_pending": [str(item)[:60] for item in (state.get("stages_pending") or [])[:20]],
        "remaining": [str(item)[:240] for item in (state.get("remaining") or [])[:20]],
        "completed_outputs": [
            str(item)[:240] for item in (state.get("completed_outputs") or [])[:20]
        ],
        "sources_count": max(0, int(state.get("sources_count") or 0)),
        "stage_signature": str(state.get("stage_signature") or "")[:32],
        "workbook_result": state.get("workbook_result")
        if isinstance(state.get("workbook_result"), dict)
        else None,
    }
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result["task_state"] = compact
        task.result = result
        await session.commit()


async def autocontinue_started(deps: Deps, task_id: str, continuation_task_id: str) -> bool:
    """Atomically claim the single auto-continuation slot for a source task.

    The claim is a durable ``settings`` row inserted with ON CONFLICT DO
    NOTHING, so two concurrent workers (or a restart racing the first claim)
    can never both win — exactly one returns True. The caller still writes
    the human-readable ``result.autocontinue`` marker through this function
    for status/history; the claim row is the authoritative lock.
    """

    claim_key = f"autocontinue:{task_id}"
    payload = {"task_id": continuation_task_id, "at": _iso(_utcnow())}
    async with deps.session_factory() as session:
        bind = session.get_bind()
        dialect = getattr(getattr(bind, "dialect", None), "name", "")
        if dialect == "sqlite":
            statement = (
                sqlite_insert(Setting)
                .values(key=claim_key, value=payload)
                .on_conflict_do_nothing(index_elements=["key"])
            )
            outcome = await session.execute(statement)
            claimed = getattr(outcome, "rowcount", 0) == 1
        else:
            existing = await session.get(Setting, claim_key)
            if existing is not None:
                claimed = False
            else:
                try:
                    session.add(Setting(key=claim_key, value=payload))
                    await session.commit()
                    claimed = True
                except IntegrityError:
                    await session.rollback()
                    claimed = False
        if not claimed:
            await session.rollback()
            return False
        await session.commit()
    # Record the marker on the task row for history/status readers.
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is not None:
            result = _as_dict(task.result)
            if not (
                isinstance(result.get("autocontinue"), dict)
                and result["autocontinue"].get("task_id")
            ):
                result["autocontinue"] = payload
                task.result = result
                await session.commit()
    log.info("agent_task.autocontinue_claimed", source_task=task_id, task_slug=continuation_task_id)
    return True


async def release_autocontinue(deps: Deps, task_id: str) -> None:
    """Release an auto-continuation claim when scheduling failed after the claim."""

    async with deps.session_factory() as session:
        row = await session.get(Setting, f"autocontinue:{task_id}")
        if row is not None:
            await session.delete(row)
        task = await session.get(Task, task_id)
        if task is not None:
            result = _as_dict(task.result)
            if isinstance(result.get("autocontinue"), dict):
                result.pop("autocontinue", None)
                task.result = result
        await session.commit()


async def mark_cancelled(deps: Deps, task_id: str) -> None:
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "partial": bool(result.get("partial", False)),
                "cancelled": True,
                "finished_at": _iso(_utcnow()),
            }
        )
        task.result = result
        task.status = "cancelled"
        task.finished_at = _utcnow()
        await session.commit()


async def request_cancel(deps: Deps, task_id: str, chat_id: str) -> bool:
    """Mark an owner's task for cancellation; the worker observes the flag."""
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None or task.reply_chat_id != chat_id or task.status in TERMINAL:
            return False
        plan = _as_dict(task.plan)
        plan["cancel_requested"] = True
        task.plan = plan
        await session.commit()
        return True


async def set_pause_state(
    deps: Deps,
    task_id: str,
    *,
    paused: bool,
    requested: bool = False,
) -> bool:
    """Persist a pause/resume boundary so a restart can see it."""
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None or task.status in TERMINAL:
            return False
        plan = _as_dict(task.plan)
        plan["paused"] = bool(paused)
        plan["pause_requested"] = bool(requested)
        task.plan = plan
        await session.commit()
        return True


async def seed_resumed_state(
    deps: Deps,
    task_id: str,
    source: TaskSnapshot,
    *,
    artifacts: Sequence[ArtifactLike | dict[str, Any]] = (),
    checkpoint: Path | None = None,
) -> bool:
    """Copy a prior checkpoint/progress into a fresh resumable task record.

    The new record is a normal ``running`` task. Only verified artifacts that
    were seeded into the resumed workspace are recorded, and the prior task id
    is retained as provenance instead of being overwritten.
    """
    resolved, digest = (
        await asyncio.to_thread(_checkpoint_meta, checkpoint, None)
        if checkpoint is not None
        else (None, None)
    )
    now = _iso(_utcnow())
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return False
        plan = _as_dict(task.plan)
        plan["goal"] = source.goal[:8000]
        plan["resumed_from"] = source.task_id
        plan["progress"] = [
            {"at": now, "text": text.strip()[:2000], "sequence": index, "inherited": True}
            for index, text in enumerate(source.progress[-40:], 1)
            if text.strip()
        ]
        plan["checkpoint"] = (
            {"path": str(resolved), "sha256": digest, "at": now} if resolved is not None else None
        )
        # Bounded recovery (incident 2026-12-22): the chain depth travels with
        # the logical task so a continuation cannot restart the full task
        # indefinitely, and the inherited artifact hashes let delivery skip
        # files the owner already received from the parent attempt.
        plan["continuation_depth"] = source.continuation_depth + 1
        plan["inherited_hashes"] = sorted(
            {
                str(item.get("sha256") or "")
                for item in artifacts
                if isinstance(item, dict) and item.get("sha256")
            }
        )
        plan["paused"] = False
        plan["pause_requested"] = False
        plan["cancel_requested"] = False
        plan["inherited_stage_signature"] = source.stage_signature
        plan["inherited_stages_done"] = list(source.stages_done)
        # Cumulative chain inventory: earlier attempts' verified artifacts keep
        # travelling with the chain so a depth-N continuation seeds and
        # validates every file produced anywhere in the chain.
        plan["chain_inventory"] = [
            {
                "name": str(item.get("name") or ""),
                "size": int(item.get("size") or 0),
                "sha256": str(item.get("sha256") or ""),
            }
            for item in source.chain_inventory
            if item.get("name") and item.get("sha256")
        ]
        task.plan = plan
        result = _as_dict(task.result)
        result.update(
            {
                "schema": TASK_SCHEMA,
                "partial": False,
                "resumed_from": source.task_id,
                "artifacts": [_artifact_dict(item) for item in artifacts],
                "task_state": None,
            }
        )
        task.result = result
        task.status = "running"
        task.started_at = _utcnow()
        task.finished_at = None
        task.error = None
        await session.commit()
        return True


def _relative_artifact_name(raw: str, task_id: str | None = None) -> str:
    text = str(raw or "").replace("\\", "/").strip()
    if not text:
        return ""
    if text.startswith("/workspace/"):
        return text[len("/workspace/") :].lstrip("/")
    parts = [part for part in text.split("/") if part]
    if task_id:
        for index, part in enumerate(parts):
            if part == task_id and index + 1 < len(parts):
                return "/".join(parts[index + 1 :])
    return parts[-1] if parts else ""


def chain_inventory_from(
    plan: dict[str, Any], result: dict[str, Any], *, task_id: str | None = None
) -> tuple[dict[str, Any], ...]:
    """Cumulative verified artifact inventory of one task chain.

    ``plan["chain_inventory"]`` carries what earlier attempts produced or held
    (written by ``seed_resumed_state``); ``result["artifacts"]`` adds what this
    attempt delivered. Entries are deduplicated by (name, size, sha256).
    """

    seen: set[tuple[str, int, str]] = set()
    items: list[dict[str, Any]] = []

    def _add(entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        sha = str(entry.get("sha256") or "")
        if not sha:
            return
        name = str(entry.get("name") or "") or _relative_artifact_name(
            str(entry.get("path") or ""), task_id
        )
        if not name:
            return
        size = int(entry.get("size") or 0)
        key = (name, size, sha)
        if key in seen:
            return
        seen.add(key)
        items.append({"name": name, "size": size, "sha256": sha})

    for entry in plan.get("chain_inventory") or []:
        _add(entry)
    for entry in result.get("artifacts") or []:
        _add(entry)
    return tuple(items)


async def snapshot(deps: Deps, task_id: str, chat_id: str | None = None) -> TaskSnapshot | None:
    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None or (chat_id is not None and task.reply_chat_id != chat_id):
            return None
        plan = _as_dict(task.plan)
        result = _as_dict(task.result)
        raw_artifacts = result.get("artifacts")
        artifacts = (
            tuple(dict(item) for item in raw_artifacts if isinstance(item, dict))
            if isinstance(raw_artifacts, list)
            else ()
        )
        return TaskSnapshot(
            task_id=task.id,
            chat_id=task.reply_chat_id,
            goal=task.goal,
            status=task.status,
            progress=tuple(
                str(item.get("text", "")) for item in _progress_list(plan.get("progress"))
            ),
            partial=bool(result.get("partial", False)),
            artifacts=artifacts,
            error=(str(task.error.get("detail", "")) if isinstance(task.error, dict) else None),
            cancel_requested=bool(plan.get("cancel_requested", False)),
            checkpoint=(
                str(plan["checkpoint"].get("path"))
                if isinstance(plan.get("checkpoint"), dict) and plan["checkpoint"].get("path")
                else None
            ),
            paused=bool(plan.get("paused", False)),
            continuation_depth=int(plan.get("continuation_depth", 0) or 0),
            inherited_hashes=frozenset(
                str(item) for item in (plan.get("inherited_hashes") or []) if item
            ),
            stage_signature=str((result.get("task_state") or {}).get("stage_signature") or ""),
            stages_done=tuple(
                str(item) for item in ((result.get("task_state") or {}).get("stages_done") or [])
            ),
            stages_pending=tuple(
                str(item) for item in ((result.get("task_state") or {}).get("stages_pending") or [])
            ),
            sources_count=int((result.get("task_state") or {}).get("sources_count") or 0),
            inherited_stage_signature=str(plan.get("inherited_stage_signature") or ""),
            inherited_stages_done=tuple(
                str(item) for item in (plan.get("inherited_stages_done") or [])
            ),
            chain_inventory=chain_inventory_from(plan, result, task_id=task.id),
        )


async def safe(action: str, awaitable: Any) -> None:
    """Await a record operation without letting telemetry break the task."""
    try:
        await awaitable
    except Exception as exc:
        log.warning(
            "task_record.write_failed",
            action=action,
            error=type(exc).__name__,
        )


__all__ = [
    "TASK_SCHEMA",
    "TERMINAL",
    "TaskSnapshot",
    "append_progress",
    "chain_inventory_from",
    "create_or_touch",
    "mark_awaiting_input",
    "mark_cancelled",
    "mark_failed",
    "mark_partial",
    "mark_succeeded",
    "record_task_state",
    "release_autocontinue",
    "request_cancel",
    "safe",
    "seed_resumed_state",
    "set_checkpoint",
    "set_pause_state",
    "snapshot",
]
