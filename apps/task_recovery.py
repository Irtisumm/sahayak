"""Owner-scoped recovery for interrupted Phase 7A tasks.

Sits on top of :mod:`apps.task_records` and the existing ``tasks`` table. It
detects tasks left ``running`` after a worker exit or restart, decides whether
saved progress can be resumed or retried, builds a truthful continuation prompt
from verified artifacts only, and marks stale records failed with an explicit
``interrupted`` reason. It never claims completion.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select

from apps.task_records import TASK_SCHEMA, TaskSnapshot, chain_inventory_from
from core.db.models import ChannelIdentity, Task

if TYPE_CHECKING:
    from core.deps import Deps

VALID_ACTIONS = frozenset({"resume", "retry", "fail"})
INTERRUPTED_REASON = "interrupted: worker stopped before completion; task did not finish"


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """One recovery choice for an interrupted task."""

    action: str
    reason: str

    def __post_init__(self) -> None:
        if self.action not in VALID_ACTIONS:
            raise ValueError(f"invalid recovery action: {self.action!r}")
        if not self.reason.strip():
            raise ValueError("recovery reason must not be empty")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=UTC).isoformat()


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _to_snapshot(task: Task) -> TaskSnapshot:
    plan, result = _as_dict(task.plan), _as_dict(task.result)
    raw_artifacts, raw_progress = result.get("artifacts"), plan.get("progress")
    artifacts = (
        tuple(dict(item) for item in raw_artifacts if isinstance(item, dict))
        if isinstance(raw_artifacts, list)
        else ()
    )
    progress = (
        tuple(str(item.get("text", "")) for item in raw_progress if isinstance(item, dict))
        if isinstance(raw_progress, list)
        else ()
    )
    error = task.error
    return TaskSnapshot(
        task_id=task.id,
        chat_id=task.reply_chat_id,
        goal=task.goal,
        status=task.status,
        progress=progress,
        partial=bool(result.get("partial", False)),
        artifacts=artifacts,
        error=str(error.get("detail", "")) if isinstance(error, dict) else None,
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


async def _owner_scope(deps: Deps, session: Any) -> Any | None:
    """Return a filter matching only the configured owner's tasks."""
    owner_chat = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner_chat:
        return None
    owner_user_id = await session.scalar(
        select(ChannelIdentity.user_id).where(
            ChannelIdentity.channel == "telegram",
            ChannelIdentity.channel_user_id == owner_chat,
        )
    )
    filters = [Task.reply_chat_id == owner_chat]
    if owner_user_id is not None:
        filters.append(Task.user_id == owner_user_id)
    return or_(*filters)


async def find_interrupted(deps: Deps, older_than_seconds: float = 300.0) -> list[TaskSnapshot]:
    """Return the owner's ``running`` tasks whose ``started_at`` is stale."""
    cutoff = _utcnow() - timedelta(seconds=max(0.0, float(older_than_seconds)))
    async with deps.session_factory() as session:
        scope = await _owner_scope(deps, session)
        if scope is None:
            return []
        rows = (
            await session.scalars(
                select(Task)
                .where(
                    Task.status == "running",
                    Task.started_at.is_not(None),
                    Task.started_at <= cutoff,
                    scope,
                )
                .order_by(Task.started_at.asc(), Task.id.asc())
            )
        ).all()
        return [_to_snapshot(row) for row in rows]


def decide_recovery(snapshot: TaskSnapshot) -> RecoveryDecision:
    """Choose resume, retry or fail from the saved state of an interrupted task."""
    if snapshot.cancel_requested:
        return RecoveryDecision("fail", "owner requested cancellation before interruption")
    if snapshot.status != "running":
        return RecoveryDecision("fail", f"task is not running (status={snapshot.status})")
    if any(text.strip() for text in snapshot.progress) or any(
        a.get("verified") is True for a in snapshot.artifacts
    ):
        return RecoveryDecision("resume", "saved progress or verified artifacts can be reused")
    return RecoveryDecision("retry", "no usable progress was recorded")


def build_resume_prompt(
    snapshot: TaskSnapshot,
    *,
    artifacts: Sequence[dict[str, Any]] | None = None,
    checkpoint_path: str | None = None,
) -> str:
    """Build a continuation prompt that reuses verified work and avoids repeats.

    ``artifacts`` and ``checkpoint_path`` let a resumed run describe the files
    as they exist in the fresh workspace (``/workspace/...``) instead of the
    previous task's host paths.
    """
    lines = [
        "Resume this interrupted task from its saved state.",
        "Do not repeat steps that are already completed. Do not recreate, redo or "
        "re-deliver the verified artifacts listed below.",
        "",
        "Original goal:",
        snapshot.goal.strip() or "(no goal recorded)",
        "",
        "Progress already recorded:",
    ]
    progress = [text.strip() for text in snapshot.progress if text.strip()]
    if progress:
        lines.extend(f"{index}. {text}" for index, text in enumerate(progress, 1))
    else:
        lines.append("(no progress recorded)")
    if checkpoint_path:
        lines.extend(["", f"Resume checkpoint: {checkpoint_path}"])
    lines.extend(["", "Verified artifacts already produced (reuse existing files):"])
    verified = (
        list(artifacts)
        if artifacts is not None
        else [
            artifact
            for artifact in snapshot.artifacts
            if artifact.get("verified") is True and str(artifact.get("path") or "").strip()
        ]
    )
    if verified:
        for artifact in verified:
            lines.append(
                f"- {str(artifact['path']).strip()} "
                f"(size={artifact.get('size', 0)}, sha256={artifact.get('sha256', '')})"
            )
    else:
        lines.append("(none verified yet)")
    lines.extend(
        [
            "",
            "",
            "Saved working memory in the workspace (internal; never sent to the owner):",
            "- /workspace/state/requirements.json — the owner's complete, unchanged request",
            "- /workspace/state/progress.json — completed and pending stages",
            "- /workspace/state/sources.jsonl — sources already collected (do not re-fetch)",
            "- /workspace/state/workbook_spec.json — structured spreadsheet data, if present",
            "",
            "Read those state files first, continue only from the first unfinished stage, "
            "and do not repeat completed research or re-read whole reports and pages. "
            "Append any new findings to the same state files and update progress.json as "
            "each stage completes. For a missing spreadsheet deliverable, fill "
            "state/workbook_spec.json from the saved data and render it with "
            "python3 /workspace/state/sahayak_workbook.py /workspace/state/workbook_spec.json .",
            "",
            "Continue from the last completed step, finish only the remaining work, and "
            "verify the result. Report honestly if any part still cannot be completed.",
        ]
    )
    return "\n".join(lines)


async def mark_interrupted(deps: Deps, task_id: str) -> bool:
    """Mark an owner's running task failed with an honest interrupted reason."""
    async with deps.session_factory() as session:
        scope = await _owner_scope(deps, session)
        if scope is None:
            return False
        task = await session.scalar(select(Task).where(Task.id == task_id, scope))
        if task is None or task.status != "running":
            return False
        now = _utcnow()
        result = _as_dict(task.result)
        result.update(
            {
                "schema": result.get("schema", TASK_SCHEMA),
                "partial": bool(result.get("partial", False)),
                "interrupted": True,
                "finished_at": _iso(now),
            }
        )
        task.result = result
        task.status = "failed"
        task.finished_at = now
        task.error = {"code": "interrupted", "detail": INTERRUPTED_REASON}
        await session.commit()
        return True


__all__ = [
    "INTERRUPTED_REASON",
    "RecoveryDecision",
    "build_resume_prompt",
    "decide_recovery",
    "find_interrupted",
    "mark_interrupted",
]
