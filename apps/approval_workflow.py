"""Owner-scoped Telegram approval for browser form submissions.

The approval is recorded durably before any browser task is scheduled. The
callback consumes the pending row with an atomic status transition, so the same
approval cannot submit twice. The browser task itself receives the exact URL and
field values that the owner approved.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from core.channels.schema import Button
from core.db.models import Approval, Outbox

if TYPE_CHECKING:
    from core.deps import Deps

ACTION = "browser_form_submit"
CALLBACK_PREFIX = "approval:"
APPROVAL_TTL = timedelta(minutes=30)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _validated_url(raw: str) -> str:
    from apps.browser_contract import validate_browser_url

    return validate_browser_url(raw.strip())


def _parse_fields(tokens: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for token in tokens:
        name, separator, value = token.partition("=")
        if not separator or not name.strip():
            raise ValueError("fields must be name=value")
        fields[name.strip()[:80]] = value.strip()[:2000]
    if not fields:
        raise ValueError("at least one form field is required")
    if len(fields) > 20:
        raise ValueError("too many form fields")
    return fields


async def create_form_approval_fields(
    deps: Deps, chat_id: str, url: str, fields: dict[str, str]
) -> Approval:
    """Create a pending approval from already-prepared browser fields."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        raise PermissionError("approval requests are owner-only")
    destination = _validated_url(url)
    if not fields:
        raise ValueError("no form fields were prepared")
    cleaned = {
        str(key).strip()[:80]: str(value).strip()[:2000]
        for key, value in fields.items()
        if str(key).strip()
    }
    if not cleaned or len(cleaned) > 20:
        raise ValueError("prepared form fields are invalid")
    approval_id = f"apr_{uuid.uuid4().hex}"
    now = _utcnow()
    summary = (
        "Browser form submission\n"
        f"Destination: {destination}\n"
        f"Fields: {', '.join(f'{key}={value}' for key, value in cleaned.items())}"
    )
    async with deps.session_factory() as session:
        session.add(
            Approval(
                id=approval_id,
                kind="action",
                summary=summary[:4000],
                payload={"action": ACTION, "url": destination, "fields": cleaned, "chat_id": owner},
                status="pending",
                expires_at=now + APPROVAL_TTL,
            )
        )
        session.add(
            Outbox(
                channel="telegram",
                chat_id=owner,
                payload={
                    "text": (
                        "Approval required — submit this prepared browser form once?\n\n"
                        f"{summary}\n\nApproval ID: {approval_id}\n"
                        "This approval is one-time and expires in 30 minutes. "
                        "Reply naturally with approve/reject, or use the buttons."
                    ),
                    "buttons": [
                        [
                            Button(
                                text="Approve submit",
                                callback_data=f"{CALLBACK_PREFIX}{approval_id}:approve",
                            ).model_dump(),
                            Button(
                                text="Reject",
                                callback_data=f"{CALLBACK_PREFIX}{approval_id}:reject",
                            ).model_dump(),
                        ]
                    ],
                },
                dedupe_key=f"approval:{approval_id}:request",
            )
        )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")
    return Approval(
        id=approval_id,
        kind="action",
        summary=summary,
        payload={"action": ACTION, "url": destination, "fields": cleaned, "chat_id": owner},
        status="pending",
        expires_at=now + APPROVAL_TTL,
    )


async def create_form_approval(
    deps: Deps, chat_id: str, url: str, tokens: list[str]
) -> Approval:
    """Create a pending approval and send its exact action/destination buttons."""
    settings = deps.settings
    owner = str(getattr(settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        raise PermissionError("approval requests are owner-only")
    destination = _validated_url(url)
    fields = _parse_fields(tokens)
    approval_id = f"apr_{uuid.uuid4().hex}"
    now = _utcnow()
    summary = (
        "Browser form submission\n"
        f"Destination: {destination}\n"
        f"Fields: {', '.join(f'{key}={value}' for key, value in fields.items())}"
    )
    async with deps.session_factory() as session:
        session.add(
            Approval(
                id=approval_id,
                kind="action",
                summary=summary[:4000],
                payload={"action": ACTION, "url": destination, "fields": fields, "chat_id": owner},
                status="pending",
                expires_at=now + APPROVAL_TTL,
            )
        )
        session.add(
            Outbox(
                channel="telegram",
                chat_id=owner,
                payload={
                    "text": (
                        "Approval required — submit this browser form once?\n\n"
                        f"{summary}\n\n"
                        f"Approval ID: {approval_id}\n"
                        "This approval is one-time and expires in 30 minutes."
                    ),
                    "buttons": [
                        [
                            Button(
                                text="Approve submit",
                                callback_data=f"{CALLBACK_PREFIX}{approval_id}:approve",
                            ).model_dump(),
                            Button(
                                text="Reject",
                                callback_data=f"{CALLBACK_PREFIX}{approval_id}:reject",
                            ).model_dump(),
                        ]
                    ],
                },
                dedupe_key=f"approval:{approval_id}:request",
            )
        )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")
    return Approval(
        id=approval_id,
        kind="action",
        summary=summary,
        payload={"action": ACTION, "url": destination, "fields": fields, "chat_id": owner},
        status="pending",
        expires_at=now + APPROVAL_TTL,
    )


async def pending_approvals(deps: Deps, chat_id: str) -> list[Approval]:
    """Return this owner's live pending approvals, newest first."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        return []
    now = _utcnow()
    async with deps.session_factory() as session:
        rows = (
            await session.scalars(
                select(Approval)
                .where(Approval.status == "pending")
                .order_by(Approval.expires_at.asc())
            )
        ).all()
    live: list[Approval] = []
    for row in rows:
        payload = dict(row.payload or {})
        if str(payload.get("chat_id") or "") != owner:
            continue
        if row.expires_at is not None and row.expires_at <= now:
            continue
        live.append(row)
    return live


async def decide_approval(
    deps: Deps, chat_id: str, approval_id: str, decision: str
) -> str:
    """Consume one exact pending approval and schedule its external action."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        return "এই অনুমোদনটি আপনার জন্য নয়।"
    if decision not in {"approve", "reject"}:
        return "অনুমোদনের সিদ্ধান্তটি সঠিক নয়।"
    now = _utcnow()
    async with deps.session_factory() as session:
        row = await session.scalar(select(Approval).where(Approval.id == approval_id))
        if row is None or row.status != "pending":
            return "এই অনুমোদনটি ইতিমধ্যে ব্যবহৃত বা বাতিল হয়েছে।"
        if row.expires_at is not None and row.expires_at <= now:
            await session.execute(
                update(Approval)
                .where(Approval.id == approval_id, Approval.status == "pending")
                .values(status="expired", decided_at=now)
            )
            await session.commit()
            return "এই অনুমোদনের সময় শেষ হয়েছে।"
        payload = dict(row.payload or {})
        if payload.get("action") != ACTION:
            return "এই অনুমোদনটি সমর্থিত নয়।"
        new_status = "approved" if decision == "approve" else "rejected"
        result = await session.execute(
            update(Approval)
            .where(Approval.id == approval_id, Approval.status == "pending")
            .values(status=new_status, decided_at=now)
        )
        if getattr(result, "rowcount", 0) != 1:
            await session.rollback()
            return "এই অনুমোদনটি ইতিমধ্যে ব্যবহৃত হয়েছে।"
        await session.commit()
    if decision == "reject":
        return "ফর্মটি জমা দেওয়া হয়নি; অনুমোদন বাতিল করা হয়েছে।"
    url = str(payload.get("url") or "")
    fields = payload.get("fields") or {}
    if not url or not isinstance(fields, dict):
        return "অনুমোদনের তথ্য অসম্পূর্ণ; কিছু জমা দেওয়া হয়নি।"
    from apps.agent_tasks import agent_task_enabled, schedule_agent_task

    if not agent_task_enabled(deps):
        return "ব্রাউজার রানার কনফিগার করা নেই; কিছু জমা দেওয়া হয়নি।"
    rendered = ", ".join(f"{key}={value}" for key, value in fields.items())
    prompt = (
        "Use exactly two browser tool calls, no DOM inspection and no click_at_xy. "
        f"Call 1: browser JavaScript that opens {url}, sets {rendered} on the form fields, "
        "and calls document.querySelector('form').submit() once. "
        "Call 2: save a screenshot to /workspace/form_submission.png. Then finish."
    )
    schedule_agent_task(deps, owner, prompt)
    return f"অনুমোদিত — একবার ফর্ম জমা দেওয়ার কাজ শুরু হয়েছে। ({approval_id})"


async def handle_approval_callback(deps: Deps, chat_id: str, data: str) -> str:
    """Parse an inline callback and delegate to the one-time decision path."""
    if not data.startswith(CALLBACK_PREFIX):
        return "অজানা অনুমোদন বোতাম।"
    body = data[len(CALLBACK_PREFIX) :]
    approval_id, separator, decision = body.partition(":")
    if not separator or decision not in {"approve", "reject"}:
        return "অনুমোদন বোতামটি সঠিক নয়।"
    return await decide_approval(deps, chat_id, approval_id, decision)


def callback_hash(approval_id: str) -> str:
    """Stable short digest for logs/tests without exposing the approval id."""
    return hashlib.sha256(approval_id.encode()).hexdigest()[:12]


__all__ = [
    "ACTION",
    "CALLBACK_PREFIX",
    "callback_hash",
    "create_form_approval",
    "create_form_approval_fields",
    "decide_approval",
    "handle_approval_callback",
    "pending_approvals",
]
