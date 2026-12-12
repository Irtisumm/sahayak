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

from apps.memory import (
    extract_preferences,
    format_preferences,
    load_preferences,
    prune_messages,
    save_preferences,
)
from core.agent.executor import chat_with_tools
from core.channels.schema import UnifiedMessage
from core.db.models import Conversation, Event, Message, Outbox
from core.db.settings import get_setting, set_setting
from core.gateway import inbox
from core.memory.short_term import load_recent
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
            # Keep only the most recent turns per conversation (failure-tolerant).
            try:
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

    # Learn and recall per-user preferences (failure-tolerant: see Step 4).
    prefs: dict[str, str] = {}
    user_id = conversation.user_id if conversation else None
    if user_id is not None:
        try:
            learned = extract_preferences(unified.text or "")
            if learned:
                await save_preferences(session, user_id, learned)
                await session.flush()
            prefs = await load_preferences(session, user_id)
        except Exception:
            log.warning("memory.unavailable", exc_info=True)

    recent = await load_recent(
        session,
        inbound.conversation_id,
        limit=deps.settings.memory_context_messages,
        context_reset_at=conversation.context_reset_at if conversation else None,
    )
    messages = [{"role": "system", "content": render_system_prompt(deps.settings)}, *recent]
    if prefs:
        messages[0]["content"] += "\n\n" + format_preferences(prefs)
    registry = build_default_registry()
    messages[0]["content"] += "\n\n" + registry.protocol_prompt()
    result = await chat_with_tools(deps.llm, registry, messages, mode_override=override)
    await _record_usage(session, result)
    return result.text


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
