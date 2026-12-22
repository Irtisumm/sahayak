"""Natural-language owner controls for approvals and running tasks.

The Telegram assistant should not require slash commands. This module resolves
only unambiguous owner intents: one pending approval, or one active task. When
several exist it asks for clarification instead of guessing. Ordinary chat is
left to the model unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from apps import agent_tasks, approval_workflow, clarifications, form_workflow

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.natural_language")

_APPROVE = (
    "approve",
    "approved",
    "go ahead",
    "proceed",
    "yes",
    "ok",
    "okay",
    "do it",
    "confirm",
    "অনুমোদন",
    "সম্মতি",
    "হ্যাঁ",
    "ঠিক আছে",
    "এগিয়ে যাও",
    "অনুমতি দিলাম",
    "করে ফেলো",
    "সম্মতি দিলাম",
    "অনুমতি",
)
_REJECT = (
    "reject",
    "rejected",
    "do not",
    "don't",
    "no",
    "cancel",
    "stop",
    "বাতিল",
    "না",
    "থামাও",
    "করো না",
    "কোরো না",
    "সম্মতি দিচ্ছি না",
)
_STATUS = (
    "status",
    "progress",
    "what are you doing",
    "how is it going",
    "কাজের অবস্থা",
    "কি হচ্ছে",
    "কী হচ্ছে",
    "অগ্রগতি",
    "কতদূর",
)
_PAUSE = ("pause", "hold", "থামাও", "সাময়িকভাবে থামাও", "একটু থামাও")
_RESUME = (
    "resume",
    "continue",
    "carry on",
    "চালাও",
    "চালিয়ে যাও",
    "আবার শুরু",
    "চালু করো",
)
_CANCEL = ("cancel", "stop", "abort", "বাতিল", "বন্ধ করো", "শেষ করো")


def _contains(text: str, phrases: tuple[str, ...]) -> bool:
    # Unicode-aware whole-word matching (Bengali phrases must not match inside
    # unrelated words: 'না' inside 'তুলনা', 'থাক' inside 'থাকবে').
    return clarifications.contains_any(text, phrases)


def _ordinal(text: str) -> int | None:
    first = ("first", "1", "১", "প্রথম", "এক")
    second = ("second", "2", "২", "দ্বিতীয়", "দুই")
    if any(token in text.split() or token in text for token in first):
        return 0
    if any(token in text.split() or token in text for token in second):
        return 1
    return None


def _task_line(task: agent_tasks.task_control.TaskControlSnapshot) -> str:
    goal = (task.goal or "").strip().replace("\n", " ")[:100]
    return f"- {task.slug} — {task.status} — {goal}"


async def _resolve_task(deps: Deps, chat_id: str, text: str, action: str) -> str | None:
    live = agent_tasks.active_agent_tasks(chat_id)
    if not live:
        return None
    if action == "status":
        if len(live) == 1:
            item = live[0]
            return f"কাজ: {item.slug}\nঅবস্থা: {item.status}\nলক্ষ্য: {(item.goal or '')[:200]}"
        return "সক্রিয় কাজ:\n" + "\n".join(_task_line(item) for item in live)
    selected = _ordinal(text)
    if len(live) > 1:
        if selected is None:
            return (
                "একাধিক কাজ চলছে; কোনটি?\n"
                + "\n".join(_task_line(item) for item in live)
                + "\n\n'প্রথম' বা 'দ্বিতীয়' লিখে আবার বলুন।"
            )
        if selected >= len(live):
            return "এই নম্বরে কোনো সক্রিয় কাজ নেই।"
        task = live[selected]
    else:
        task = live[0]
    if action == "pause":
        ok = await agent_tasks.pause_agent_task(deps, chat_id, task.slug)
        return (
            "কাজটি সাময়িকভাবে থামানো হয়েছে; 'চালিয়ে যাও' বললে আবার শুরু হবে।"
            if ok
            else "কাজটি থামানো যায়নি; সম্ভবত এটি ইতিমধ্যে শেষ বা বাতিল হয়েছে।"
        )
    if action == "resume":
        result = await agent_tasks.resume_agent_task(deps, chat_id, task.slug)
        if result.status == "resumed":
            return "কাজটি আবার চালু হয়েছে।"
        if result.status == "scheduled":
            return f"সংরক্ষিত অবস্থা থেকে কাজ আবার শুরু হয়েছে: {result.slug}"
        return "কাজটি আবার চালু করা যায়নি; সম্ভবত এটি বাতিল হয়েছে।"
    if action == "cancel":
        ok = await agent_tasks.cancel_agent_task(deps, chat_id, task.slug)
        return "কাজটি বাতিল করা হয়েছে।" if ok else "কাজটি বাতিল করা যায়নি; সম্ভবত এটি ইতিমধ্যে শেষ হয়েছে।"
    return None


async def handle_owner_text(deps: Deps, chat_id: str, text: str) -> str | None:
    """Resolve an unambiguous owner intent, or return None for normal chat."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        return None
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()

    # A pending clarification (the assistant asked 3-4 questions before a big
    # task) takes precedence: the owner's next message is classified first, so
    # an unrelated chat line or a brand-new task is not swallowed as an answer.
    pending_clarification = await clarifications.load_pending(deps, chat_id)
    if pending_clarification is not None:
        kind = clarifications.classify_reply(cleaned, pending_clarification)
        if kind == "cancel":
            await clarifications.clear_pending(deps, chat_id)
            return "ঠিক আছে, সেই কাজটি বাতিল করেছি। নতুন কিছু লাগলে বলো।"
        if kind == "new_task":
            # The owner moved on: drop the stale clarification and let normal
            # routing handle the new message.
            await clarifications.clear_pending(deps, chat_id)
            log.info("clarification.abandoned_for_new_task")
            return None
        if kind == "unrelated":
            # Greeting / thanks etc.: keep the pending questions and let the
            # normal chat pipeline answer.
            return None
        prompt = clarifications.compose_resumed_prompt(
            pending_clarification.intent,
            pending_clarification.questions,
            cleaned,
            correction=kind == "correction",
        )
        if agent_tasks.agent_task_enabled(deps):
            await clarifications.clear_pending(deps, chat_id)
            agent_tasks.schedule_agent_task(deps, chat_id, prompt)
            # Single owner of the start acknowledgement (incident 2026-12-22:
            # the resume path returned a plain reply AND the task launcher
            # enqueued its own ack, so the owner saw two "started" messages).
            # The launcher's durable agent-task:<slug>:ack is the only one.
            return agent_tasks.AgentTaskAcknowledgement(agent_tasks.TASK_ACK)
        return None

    approve = _contains(lowered, _APPROVE)
    reject = _contains(lowered, _REJECT)

    pending = await approval_workflow.pending_approvals(deps, chat_id)
    if pending and (approve or reject):
        if approve and reject:
            return "অনুমোদন নাকি বাতিল — কোনটি চান? স্পষ্টভাবে বলুন।"
        decision = "approve" if approve else "reject"
        if len(pending) > 1:
            selected = _ordinal(lowered)
            if selected is None:
                lines = [
                    f"{index + 1}. {row.summary.splitlines()[0]} — {row.id}"
                    for index, row in enumerate(pending[:5])
                ]
                return (
                    "একাধিক অনুমোদন অপেক্ষমাণ; কোনটি?\n"
                    + "\n".join(lines)
                    + "\n\n'প্রথম অনুমোদন' বা '১ অনুমোদন' বলুন।"
                )
            if selected >= len(pending):
                return "এই নম্বরে কোনো অপেক্ষমাণ অনুমোদন নেই।"
            target = pending[selected]
        else:
            target = pending[0]
        return await approval_workflow.decide_approval(deps, chat_id, target.id, decision)

    intent = form_workflow.detect_form_request(cleaned)
    if intent is not None:
        url, hints = intent
        try:
            return await form_workflow.start_form_preparation(deps, chat_id, url, hints)
        except ValueError as exc:
            return f"ফর্মের URL বা তথ্য সঠিক নয়: {exc}"

    if _contains(lowered, _STATUS):
        reply = await _resolve_task(deps, chat_id, lowered, "status")
        if reply is not None:
            return reply
    for action, phrases in (
        ("pause", _PAUSE),
        ("resume", _RESUME),
        ("cancel", _CANCEL),
    ):
        if _contains(lowered, phrases):
            reply = await _resolve_task(deps, chat_id, lowered, action)
            if reply is not None:
                return reply
    return None


__all__ = ["handle_owner_text"]
