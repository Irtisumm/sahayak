"""Natural-language browser form preparation.

A form request is not executed as a generic agent task. Sahayak first opens the
page, inspects and fills the form without submitting, writes a machine-readable
plan, and only then creates the existing one-time approval record. The actual
submission task is scheduled only after that approval is consumed.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

from apps import agent_tasks, approval_workflow, task_records
from apps.browser_contract import validate_browser_url
from core.db.models import Outbox

if TYPE_CHECKING:
    from core.deps import Deps

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Strong references for fire-and-forget finalizers: the event loop only keeps
# weak references to tasks, so an unreferenced task can be garbage-collected
# mid-execution (ruff RUF006).
_PENDING_FINALIZERS: set[asyncio.Task[None]] = set()
_FORM_CUES = (
    "form",
    "ফর্ম",
    "fill",
    "পূরণ",
    "submit",
    "সাবমিট",
    "browser",
    "ব্রাউজার",
    "website",
    "ওয়েবসাইট",
)


def _clean_url(raw: str) -> str:
    return raw.rstrip(".,;:!?)]}\u0964")


def detect_form_request(text: str) -> tuple[str, dict[str, str]] | None:
    """Return (url, explicit hints) for an unambiguous browser-form request."""
    lowered = (text or "").casefold()
    match = _URL_RE.search(text or "")
    if match is None:
        return None
    if not any(cue in lowered for cue in _FORM_CUES):
        return None
    url = _clean_url(match.group(0))
    hints: dict[str, str] = {}
    for name, value in re.findall(r"([A-Za-z_][A-Za-z0-9_.-]{0,40})\s*=\s*([^\s,;]+)", text):
        hints[name] = value[:500]
    # Bengali/English natural phrasing such as "Alice নাম দিয়ে".
    name_hint = re.search(r"([A-Za-z][A-Za-z0-9 ._-]{0,60}?)\s+নাম\s+", text) or re.search(
        r"\bname\s+(?:is\s+)?([A-Za-z][A-Za-z0-9 ._-]{0,60})", text, re.I
    )
    if name_hint:
        hints.setdefault("name", name_hint.group(1).strip()[:80])
    return url, hints


async def _send_text(deps: Deps, chat_id: str, text: str, key: str) -> None:
    async with deps.session_factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id=chat_id,
                payload={"text": text},
                dedupe_key=key,
            )
        )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")


def _plan_path(snapshot: task_records.TaskSnapshot, results_dir: Path, slug: str) -> Path | None:
    root = (results_dir / slug).resolve()
    for artifact in snapshot.artifacts:
        raw = str(artifact.get("path") or "")
        if not raw.endswith("form_plan.json"):
            continue
        try:
            path = Path(raw).resolve(strict=True)
            path.relative_to(root)
        except (OSError, ValueError):
            continue
        return path
    return None


async def _finalize_preparation(
    deps: Deps,
    chat_id: str,
    slug: str,
    url: str,
    results_dir: Path,
) -> None:
    snapshot = await task_records.snapshot(deps, slug, chat_id)
    if snapshot is None or snapshot.status != "succeeded":
        await _send_text(
            deps,
            chat_id,
            "ফর্মটি প্রস্তুত করা যায়নি, তাই কোনো অনুমোদন বা সাবমিশন হয়নি।",
            f"form-prep:{slug}:failed",
        )
        return
    plan_path = _plan_path(snapshot, results_dir, slug)
    if plan_path is None:
        await _send_text(
            deps,
            chat_id,
            "ফর্মের পরিকল্পনা পাওয়া যায়নি; সাবমিশন করা হয়নি।",
            f"form-prep:{slug}:noplan",
        )
        return
    try:
        payload = json.loads(plan_path.read_text(encoding="utf-8"))
        fields = payload.get("fields")
        if not isinstance(fields, list):
            raise ValueError("fields missing")
        prepared = {
            str(item["name"]).strip()[:80]: str(item.get("value", "")).strip()[:2000]
            for item in fields
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        }
        if not prepared:
            raise ValueError("no prepared fields")
        plan_url = str(payload.get("url") or url)
        await approval_workflow.create_form_approval_fields(deps, chat_id, plan_url, prepared)
    except (OSError, ValueError, KeyError, TypeError):
        await _send_text(
            deps,
            chat_id,
            "ফর্মের তথ্য যাচাই করা যায়নি; কোনো সাবমিশন হয়নি।",
            f"form-prep:{slug}:invalid",
        )


async def start_form_preparation(deps: Deps, chat_id: str, url: str, hints: dict[str, str]) -> str:
    """Launch browser-only preparation; approval follows only after success."""
    if not agent_tasks.agent_task_enabled(deps):
        return "ব্রাউজার রানার কনফিগার করা নেই; ফর্ম প্রস্তুত করা যাবে না।"
    url = validate_browser_url(url)
    hint_text = ", ".join(f"{key}={value}" for key, value in hints.items()) or "(none)"
    prompt = (
        "Browser form preparation only. Do not submit the form. "
        f"Open {url}, inspect its controls, and fill these owner hints if they map "
        f"to real fields: {hint_text}. Leave unknown fields empty. "
        "Write /workspace/form_plan.json with exactly: "
        '{"url": "<final url>", "submitted": false, "fields": [{"name": "...", "value": "..."}]} '
        "and save /workspace/form_preview.png. Then finish."
    )
    slug = agent_tasks._task_slug(chat_id, prompt)
    task = agent_tasks.schedule_agent_task(deps, chat_id, prompt)

    def _after(_task: asyncio.Task[None]) -> None:
        config = agent_tasks.AgentTaskConfig.from_env(deps.settings)
        finalizer = asyncio.create_task(
            _finalize_preparation(deps, chat_id, slug, url, config.results_dir)
        )
        _PENDING_FINALIZERS.add(finalizer)
        finalizer.add_done_callback(_PENDING_FINALIZERS.discard)

    task.add_done_callback(_after)
    return "ফর্মটি সাবমিট না করে প্রস্তুত করছি। প্রস্তুত হলে সঠিক গন্তব্য ও মানসহ একবার সাবমিটের অনুমোদন চাইব।"


__all__ = ["detect_form_request", "start_form_preparation"]
