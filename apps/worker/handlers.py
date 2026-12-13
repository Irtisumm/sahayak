"""Worker job handlers (shared by the arq worker and the LITE MODE runner)."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog
import yaml
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from apps.bridge import (
    _OLLAMA_DOWN_NOTICE,
    assemble_context_block,
    deterministic_reply,
    render_memory_status,
)
from apps.memory import (
    answer_memory_query,
    detect_memory_query,
    extract_preferences,
    load_preferences,
    prune_messages,
    save_preferences,
    summarize_old_turns,
)
from core.agent.executor import chat_with_tools
from core.channels.schema import UnifiedMessage
from core.db.models import Conversation, Event, Message, Outbox
from core.db.settings import get_setting, set_setting
from core.gateway import inbox
from core.memory.short_term import load_recent
from core.models.llm_router import LLMUnavailable
from core.tools.registry import build_default_registry

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.worker.handlers")

_REPO = Path(__file__).resolve().parents[2]
_VERSION = "0.1.0"
_ERROR_REPLY = "দুঃখিত, কিছু একটা সমস্যা হয়েছে। একটু পরে আবার চেষ্টা করুন।"
_UNSUPPORTED_REPLY = "এই ধরনের ফাইল এখনো বুঝতে পারি না, শীঘ্রই পারব। আপাতত লিখে পাঠান।"
_CALLBACK_REPLY = "এই বোতামটি এখনো সক্রিয় নয়।"

_HELP = (
    "আমার জানা কমান্ড:\n"
    "/start — পরিচয়\n"
    "/help — এই তালিকা\n"
    "/status — সিস্টেমের অবস্থা\n"
    "/memory — আপনার প্রোফাইল, স্কিল ও মেমোরি\n"
    "/model [local|cloud|auto|fake] — LLM মোড\n"
    "/reset — কনটেক্সট রিসেট"
)


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def process_event(deps: Deps, event_id: str) -> None:
    try:
        uid = uuid.UUID(event_id)
    except (ValueError, TypeError):
        log.error("process_event.bad_id", event_id=event_id)
        return

    async with deps.session_factory() as session:
        event = await session.get(Event, uid)
        if event is None or event.status != "pending":
            return  # idempotent

        inbound: Message | None = None
        unified: UnifiedMessage | None = None
        try:
            inbound = await _inbound_message(session, event.id)
            if inbound is None:
                event.status = "processed"
                await session.commit()
                return

            unified = UnifiedMessage.model_validate(inbound.content)
            if unified.type == "text":
                try:
                    await deps.adapters["telegram"].send_typing(unified.chat_id)
                except Exception:
                    log.debug("typing_indicator_failed", event_id=event.id)

            reply = await _route(deps, session, inbound, unified)
            await _enqueue_reply(session, inbound.conversation_id, unified.chat_id, reply, event.id)
            # Compress old turns into an episodic chunk, then keep only the
            # most recent ones per conversation (all failure-tolerant).
            try:
                conversation = await session.get(Conversation, inbound.conversation_id)
                if conversation is not None and conversation.user_id is not None:
                    await summarize_old_turns(
                        session,
                        conversation.user_id,
                        inbound.conversation_id,
                        recent_keep=deps.settings.memory_max_messages,
                    )
                await prune_messages(
                    session,
                    inbound.conversation_id,
                    keep=deps.settings.memory_max_messages,
                )
            except Exception:
                log.warning("memory.prune_failed", exc_info=True)
            event.status = "processed"
        except Exception:
            log.exception("process_event.failed", event_id=event_id)
            event.status = "failed"
            if inbound is not None and unified is not None:
                try:
                    await _enqueue_reply(
                        session,
                        inbound.conversation_id,
                        unified.chat_id,
                        _ERROR_REPLY,
                        event.id,
                    )
                except Exception:
                    log.exception("error_reply_failed", event_id=event_id)
        await session.commit()

    await deps.queue.enqueue("dispatch_outbox")


async def dispatch_outbox(deps: Deps) -> int:
    from core.gateway.outbox import dispatch_outbox as run

    return await run(deps)


async def ping_job(deps: Deps) -> str:
    log.info("heartbeat")
    return "pong"


async def _inbound_message(session: AsyncSession, event_id: object) -> Message | None:
    return await session.scalar(
        select(Message).where(Message.event_id == event_id, Message.direction == "in")
    )


async def _enqueue_reply(
    session: AsyncSession,
    conversation_id: object,
    chat_id: str,
    text: str,
    event_id: object,
) -> None:
    outbound = await inbox.insert_outbound_message(session, conversation_id, text, event_id)
    session.add(
        Outbox(
            channel="telegram",
            chat_id=chat_id,
            payload={"text": text, "_message_id": outbound.id},
            dedupe_key=f"reply:{event_id}",
        )
    )
    await session.flush()


async def _route(
    deps: Deps, session: AsyncSession, inbound: Message, unified: UnifiedMessage
) -> str:
    if unified.type == "command" and unified.command:
        return await _handle_command(deps, session, inbound, unified)
    if unified.type == "callback":
        return _CALLBACK_REPLY
    if unified.type == "text":
        return await _chat_reply(deps, session, inbound, unified)
    return _UNSUPPORTED_REPLY


async def _chat_reply(
    deps: Deps, session: AsyncSession, inbound: Message, unified: UnifiedMessage
) -> str:
    override = await get_setting(session, "llm.mode")
    conversation = await session.get(Conversation, inbound.conversation_id)
    text = unified.text or ""
    registry = build_default_registry()

    # 1. Deterministic fact extraction runs BEFORE any LLM call (even if the
    #    model later times out, the fact is already persisted).
    prefs: dict[str, str] = {}
    user_id = conversation.user_id if conversation else None
    if user_id is not None:
        try:
            learned = extract_preferences(text)
            if learned:
                await save_preferences(session, user_id, learned, source_text=text)
                await session.flush()
            prefs = await load_preferences(session, user_id)
        except Exception:
            log.warning("memory.unavailable", exc_info=True)

    # 2. Direct "show me my memory" intent (no LLM round-trip).
    if "মেমোরি দেখাও" in text and user_id is not None:
        return await render_memory_status(deps, session, user_id)

    # 3. Deterministic memory recall — answered straight from SQLite (100%
    #    accurate, and works even when Ollama is down).
    category = detect_memory_query(text)
    if category is not None and user_id is not None:
        ground_truth = await answer_memory_query(
            session, user_id, inbound.conversation_id, category
        )
        if ground_truth is not None:
            return ground_truth

    # 3. Assemble context: [Profile] + [RAG] + [Recent], then call the brain.
    recent = await load_recent(
        session,
        inbound.conversation_id,
        limit=deps.settings.memory_context_messages,
        context_reset_at=conversation.context_reset_at if conversation else None,
    )
    context_block = (
        await assemble_context_block(session, user_id, prefs, text, recent)
        if user_id is not None
        else ""
    )

    messages = [{"role": "system", "content": render_system_prompt(deps.settings)}, *recent]
    if context_block:
        messages[0]["content"] += "\n\n" + context_block
    messages[0]["content"] += "\n\n" + registry.protocol_prompt()

    try:
        result = await chat_with_tools(deps.llm, registry, messages, mode_override=override)
        await _record_usage(session, result)
        return result.text
    except LLMUnavailable:
        # 4. Safety-net: never surface the test-only FakeLLM echo to a user.
        fallback = (
            await deterministic_reply(
                deps, session, user_id, inbound.conversation_id, text, registry
            )
            if user_id is not None
            else None
        )
        if fallback:
            log.warning("chat.deterministic_fallback", reason=deps.llm.last_error)
            return fallback
        return _OLLAMA_DOWN_NOTICE


async def _handle_command(
    deps: Deps, session: AsyncSession, inbound: Message, unified: UnifiedMessage
) -> str:
    command = unified.command or ""
    args = unified.command_args or []

    if command == "start":
        return f"স্বাগতম! আমি সহায়ক — {deps.settings.owner_name}-এর ব্যক্তিগত AI সহকারী। এখন কথা বলতে পারেন; /help দেখুন।"
    if command == "help":
        return _HELP
    if command == "status":
        return await _status(deps, session)
    if command == "model":
        return await _model_command(session, args)
    if command == "reset":
        conversation = await session.get(Conversation, inbound.conversation_id)
        if conversation is not None:
            conversation.context_reset_at = now_utc()
            await session.flush()
        return "নতুন করে শুরু করা হলো। আগের কথা আর মনে থাকবে না।"
    if command == "memory":
        conversation = await session.get(Conversation, inbound.conversation_id)
        if conversation is not None and conversation.user_id is not None:
            return await render_memory_status(deps, session, conversation.user_id)
        return "এখনো কোনো মেমোরি নেই।"
    return "এই কমান্ডটি চিনি না। /help দেখুন।"


async def _model_command(session: AsyncSession, args: list[str]) -> str:
    current = await get_setting(session, "llm.mode") or "auto"
    if not args:
        return f"বর্তমান LLM মোড: {current}।"
    value = args[0].lower()
    if value not in {"local", "cloud", "auto", "fake"}:
        return f"অচেনা মোড: {value}। ব্যবহার করুন: local, cloud, auto বা fake।"
    await set_setting(session, "llm.mode", value)
    return f"LLM মোড {value} এ সেট করা হলো।"


async def _status(deps: Deps, session: AsyncSession) -> str:
    db_ok = True
    try:
        await session.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    override = await get_setting(session, "llm.mode")
    mode = override or deps.settings.llm_mode
    resolved = await deps.llm._resolve_mode(mode)
    model = {
        "local": deps.settings.llm_model_smart,
        "cloud": deps.settings.llm_model_cloud or "cloud",
        "fake": "fake",
    }.get(resolved, resolved)

    today = now_utc().replace(hour=0, minute=0, second=0, microsecond=0)
    messages_today = await session.scalar(
        select(func.count()).select_from(Message).where(Message.created_at >= today)
    )
    uptime = int(time.monotonic() - deps.started_at)

    lines = [
        f"সহায়ক v{_VERSION}",
        f"আপটাইম: {uptime}s",
        f"ডাটাবেস: {'ঠিক আছে' if db_ok else 'সমস্যা'}",
        f"কিউ: {deps.settings.queue_backend}",
        f"LLM মোড: {mode} (সক্রিয়: {model})",
        f"আজকের বার্তা: {messages_today or 0}",
    ]
    if deps.llm.last_error:
        lines.append(f"শেষ ত্রুটি: {deps.llm.last_error[:120]}")
    return "\n".join(lines)


async def _record_usage(session: AsyncSession, result: Any) -> None:
    date = now_utc().strftime("%Y-%m-%d")
    key = f"usage.{date}"
    current = (await get_setting(session, key)) or {"input": 0, "output": 0}
    current["input"] = int(current.get("input", 0)) + result.input_tokens
    current["output"] = int(current.get("output", 0)) + result.output_tokens
    await set_setting(session, key, current)


def render_system_prompt(settings: Any) -> str:
    constitution = (_REPO / "prompts" / "constitution.txt").read_text(encoding="utf-8").strip()
    template = yaml.safe_load((_REPO / "prompts" / "chat_system.yaml").read_text(encoding="utf-8"))[
        "template"
    ]
    try:
        zone = ZoneInfo(getattr(settings, "local_timezone", None) or "Asia/Dhaka")
    except Exception:
        zone = ZoneInfo("Asia/Dhaka")
    now = datetime.now(zone).strftime("%Y-%m-%d %H:%M:%S")
    body = template.format(owner_name=settings.owner_name, now=now, timezone=str(zone))
    return f"{constitution}\n\n{body}"
