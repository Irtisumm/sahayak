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
from apps.capability_admin_intents import parse_capability_admin_intent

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


_PROVIDER_TERMS = (
    "provider",
    "providers",
    "model",
    "openai-compatible",
    "openai compatible",
    "প্রোভাইডার",
    "প্রভাইডার",
    "মডেল",
)
_PROVIDER_QUERY_MARKERS = (
    "currently using",
    "using",
    "current",
    "active",
    "configured",
    "which ai",
    "what ai",
    "what model",
    "which model",
    "ব্যবহার করছ",
    "ব্যবহার করা হচ্ছে",
    "বর্তমান",
    "সক্রিয়",
    "কোন মডেল",
    "কী মডেল",
    "কি মডেল",
)
_PROVIDER_SETUP_MARKERS = (
    "configure",
    "set up",
    "setup",
    "add",
    "connect",
    "switch",
    "change",
    "different",
    "another",
    "new provider",
    "নতুন প্রোভাইডার",
    "প্রোভাইডার বদল",
    "প্রোভাইডার যোগ",
    "প্রোভাইডার সেট",
    "প্রোভাইডার পরিবর্তন",
)


def _is_provider_query(lowered: str) -> bool:
    return (
        any(term in lowered for term in _PROVIDER_TERMS)
        and any(marker in lowered for marker in _PROVIDER_QUERY_MARKERS)
        and not any(marker in lowered for marker in _PROVIDER_SETUP_MARKERS)
    )


def _is_provider_setup(lowered: str) -> bool:
    return any(term in lowered for term in _PROVIDER_TERMS) and any(
        marker in lowered for marker in _PROVIDER_SETUP_MARKERS
    )


async def _provider_status_reply(deps: Deps, chat_id: str) -> str:
    """Trusted description of the selected provider and effective route."""
    from apps.provider_admin import ProviderAdminError, build_provider_admin
    from core.db.settings import get_setting

    try:
        admin = build_provider_admin(deps)
        view = await admin.current_provider(chat_id)
    except ProviderAdminError:
        # Registry runtime is not configured (e.g. no vault key): no registry
        # provider can be active, so a truthful legacy answer is possible.
        view = None
    except Exception:
        return (
            "প্রোভাইডার স্ট্যাটাস এখন যাচাই করা যায়নি; কোনো নির্বাচিত বা legacy রুট "
            "নিয়ে দাবি করা হচ্ছে না। একটু পরে আবার চেষ্টা করুন।"
        )
    async with deps.session_factory() as session:
        override = await get_setting(session, "llm.mode")
    mode = override if isinstance(override, str) and override else deps.settings.llm_mode
    if view is not None:
        lines = [
            f"সক্রিয় AI প্রোভাইডার: {view.name} ({view.id})",
            f"প্রদানকারী ধরন: {view.provider_type}",
            f"মডেল: {view.model_id}",
            f"অবস্থা: {view.status}",
        ]
        if mode not in {"auto", None}:
            lines.append(
                f"সতর্কতা: llm.mode={mode} সেট আছে; এই ওভাররাইড সক্রিয় থাকলে নির্বাচিত "
                "প্রোভাইডার ব্যবহার হবে না। /model auto দিয়ে নির্বাচিত প্রোভাইডার চালু করুন।"
            )
        else:
            lines.append("কার্যকর রুট: অনুমোদিত সক্রিয় প্রোভাইডার (registry route)।")
        return "\n".join(lines)
    resolved = mode or deps.settings.llm_mode
    if resolved == "cloud":
        model = deps.settings.llm_model_cloud or "cloud"
        label = "legacy cloud route"
    elif resolved == "local":
        model = deps.settings.llm_model_smart
        label = "local route"
    elif resolved == "fake":
        model = "fake"
        label = "deterministic test mode"
    else:
        model = str(resolved)
        label = "configured legacy route"
    return (
        "কোনো অনুমোদিত সক্রিয় প্রোভাইডার নির্বাচিত নেই।\n"
        f"সক্রিয় legacy রুট: {resolved}\n"
        f"কার্যকর মডেল: {model} ({label})\n"
        "নতুন OpenAI-compatible প্রোভাইডার যোগ করতে চাইলে বলুন অথবা /provider help দেখুন।"
    )


def _provider_setup_reply() -> str:
    return (
        "একটি নতুন OpenAI-compatible AI প্রোভাইডার নিরাপদে যোগ করতে এই ধাপগুলো লাগবে:\n"
        "১) Protected operator terminal থেকে credential vault-এ key সংরক্ষণ করুন "
        "(key Telegram বা চ্যাটে পাঠাবেন না): "
        "`python scripts/sahayak_secret.py store --owner <owner-uuid> --label <label>`\n"
        "২) এরপর শুধু non-secret metadata ও vault reference দিয়ে দিন: "
        "`/provider add name=<name> provider_type=custom base_url=https://<host>/v1 "
        "model=<model-id> secret_ref=vault://<secret-id>`\n"
        "৩) যাচাই ও অনুমোদন: `/provider validate <id>` → `/provider activate <id>` → "
        "`/provider approve <apr_...>` → `/provider use <id>`\n"
        "দরকারি তথ্য: provider name, OpenAI-compatible base URL (/v1), model id, এবং "
        "vault secret reference। এখনো কোনো প্রোভাইডার তৈরি, যাচাই বা সক্রিয় করা হয়নি।"
    )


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

    capability_intent = parse_capability_admin_intent(cleaned)
    if capability_intent is not None:
        # This safe preview path never stores config, reads secrets, probes a
        # provider, calls an integration, or changes lifecycle state. Such actions
        # remain unavailable until their durable runtime wiring and approval gates
        # are complete.
        if capability_intent.operation is None or capability_intent.capability_kind is None:
            details = "\n".join(capability_intent.questions)
            return "কোন সক্ষমতা-পরিচালনার কাজটি চান তা স্পষ্ট করুন।\n" + details
        if capability_intent.operation == "list":
            if capability_intent.capability_kind == "provider":
                from apps.provider_admin import build_provider_admin

                try:
                    views = await build_provider_admin(deps).list_metadata(str(chat_id))
                except Exception:
                    views = None
                if views is not None:
                    lines = ["প্রোভাইডার তালিকা (কোনো পরিবর্তন করা হয়নি):"]
                    if not views:
                        lines.append("- কোনো প্রোভাইডার নেই।")
                    for view in views:
                        mark = " [selected]" if view.selected else ""
                        lines.append(
                            f"- {view.name} — {view.model_id} — {view.status} — id={view.id}{mark}"
                        )
                    return "\n".join(lines)
            return (
                "সক্ষমতার তালিকা এখনো নিরাপদভাবে দেখানোর জন্য রেজিস্ট্রি runtime-এ যুক্ত নয়। "
                "কোনো পরিবর্তন করা হয়নি।"
            )
        if capability_intent.operation in {"test", "activate", "disable", "revoke"}:
            if capability_intent.target_name is None:
                details = "\n".join(capability_intent.questions)
                return "নির্দিষ্ট capability target না পাওয়ায় কোনো operation করা হয়নি।\n" + details
            if capability_intent.operation == "activate":
                suffix = (
                    "\nনির্দিষ্ট মালিক-অনুমোদনের পর সক্রিয়করণ হবে; এই preview-তে "
                    "কোনো activation অনুমোদন তৈরি করা হয়নি।"
                )
            else:
                suffix = ""
            return (
                f"অনুরোধটি বুঝেছি: {capability_intent.operation} "
                f"{capability_intent.capability_kind}."
                f"\n{capability_intent.operation_description}"
                f"\nএই operation এখনো runtime-এ চালু নয়; কোনো পরিবর্তন করা হয়নি।"
                f"{suffix}"
            )
        if capability_intent.operation == "add":
            missing = "\n".join(f"- {field}" for field in capability_intent.missing_fields)
            questions = "\n".join(capability_intent.questions)
            if missing:
                return (
                    "নতুন capability তৈরি করা হয়নি। প্রয়োজনীয় তথ্যের উত্তর দিন:"
                    + f"\n{missing}"
                    + (f"\n{questions}" if questions else "")
                )
            return (
                "নতুন capability সংরক্ষণের operation এই runtime-এ যুক্ত নয়; "
                "কোনো configuration তৈরি বা সংরক্ষণ করা হয়নি।"
            )

    if _is_provider_query(cleaned.casefold()):
        return await _provider_status_reply(deps, chat_id)
    if _is_provider_setup(cleaned.casefold()):
        return _provider_setup_reply()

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
