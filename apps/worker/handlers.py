"""Worker job handlers (shared by the arq worker and the LITE MODE runner)."""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog
import yaml
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.agent_tasks import (
    TASK_ACK,
    AgentTaskAcknowledgement,
    agent_task_enabled,
    schedule_agent_task,
)
from apps.bridge import (
    _OLLAMA_DOWN_NOTICE,
    assemble_context_block,
    deterministic_local_answer,
    deterministic_recall_answer,
    deterministic_tool_answer,
    is_compound_request,
    render_memory_status,
)
from apps.memory import (
    answer_memory_query,
    detect_forget_intent,
    detect_memory_query,
    extract_preferences,
    find_fact_answer,
    forget_all_requested,
    forget_fact,
    is_recall_query,
    load_preferences,
    personal_fact_query,
    prune_messages,
    save_preferences,
    summarize_old_turns,
)
from core.agent.executor import chat_with_tools
from core.channels.schema import UnifiedMessage
from core.db.models import Conversation, MemoryFact, Message, Outbox, UserPreference
from core.db.settings import get_setting, set_setting
from core.gateway import inbox
from core.memory.facts import ACTIVE
from core.memory.short_term import load_recent
from core.models.llm_router import LLMUnavailable
from core.tools.registry import build_default_registry

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.worker.handlers")

# Serializes event processing within one process (LITE MODE is single-process;
# cross-process duplicate deliveries are prevented by the PID file lock).
_EVENT_PROCESS_LOCK = asyncio.Lock()

_REPO = Path(__file__).resolve().parents[2]
_VERSION = "0.1.0"
_ERROR_REPLY = "দুঃখিত, কিছু একটা সমস্যা হয়েছে। একটু পরে আবার চেষ্টা করুন।"
_UNSUPPORTED_REPLY = "এই ধরনের ফাইল এখনো বুঝতে পারি না, শীঘ্রই পারব। আপাতত লিখে পাঠান।"
_CALLBACK_REPLY = "এই বোতামটি এখনো সক্রিয় নয়।"
# D3: honest notice used when a reply claims storage but no fact was durably
# committed for this owner (the commit failed or nothing was learnable).
_MEMORY_NOT_STORED_NOTICE = "মনে রাখতে সমস্যা হয়েছে, আবার চেষ্টা করুন।"
# Deterministic detector for a model-generated STORAGE acknowledgement. Kept
# narrow: only explicit "I remembered / I will remember / saved" phrases count,
# so ordinary replies are never gated.
_STORAGE_ACK_RE = re.compile(
    r"মনে\s*রাখলাম|মনে\s*রাখা\s*হলো|মনে\s*রেখেছি|মনে\s*রাখব"
    r"|সংরক্ষণ\s*করেছি|স্টোর\s*করেছি"
    r"|\bremembered\b|\bi(?:'ll| will)\s+remember\b|\bnoted\b|\bsaved\b",
    re.I,
)

_HELP = (
    "আমার জানা কমান্ড:\n"
    "/start — পরিচয়\n"
    "/help — এই তালিকা\n"
    "/status — সিস্টেমের অবস্থা\n"
    "/memory — আপনার প্রোফাইল, স্কিল ও মেমোরি\n"
    "/model [local|cloud|auto|fake] — LLM মোড\n"
    "/task <text> — ফাইল, কোড বা গবেষণার কাজ চালান\n"
    "/reset — কনটেক্সট রিসেট"
)
_TASK_USAGE = "ব্যবহার: /task <text>"
_TASK_DISABLED_REPLY = "ফাইল তৈরির এজেন্ট কাজ এখন সক্রিয় নয়।"
_TASK_ACTIONS = ("বানাও", "তৈরি কর", "build", "create", "গবেষণা", "research")
_TASK_DELIVERABLES = (
    "পিডিএফ",
    "pdf",
    "এক্সেল",
    "excel",
    "স্প্রেডশিট",
    "spreadsheet",
    "ওয়েবসাইট",
    "website",
    "কোড",
    "code",
    "রিপোর্ট",
    "report",
    "ফাইল",
    "file",
    "ডকুমেন্ট",
    "document",
)


def _contains_keyword(text: str, keyword: str) -> bool:
    if keyword.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", text) is not None
    return keyword in text


def _task_intent(text: str) -> bool:
    """Require both an execution action and a file-like deliverable."""

    folded = text.casefold()
    return any(_contains_keyword(folded, word) for word in _TASK_ACTIONS) and any(
        _contains_keyword(folded, word) for word in _TASK_DELIVERABLES
    )


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def process_event(deps: Deps, event_id: str) -> None:
    try:
        uid = uuid.UUID(event_id)
    except (ValueError, TypeError):
        log.error("process_event.bad_id", event_id=event_id)
        return

    from core.gateway.events import claim_event

    # TX-1 (short): claim the event with a durable lease token, then load the
    # inbound message. NO slow work (LLM, tools, network) happens inside a
    # transaction - a SQLite write lock held across an LLM call caused live
    # "database is locked" errors (Phase 01B Task A).
    async with deps.session_factory() as session:
        token = await claim_event(session, uid, lease_seconds=600)
        if token is None:
            return  # not pending, or another worker holds a live lease
        inbound = await _inbound_message(session, uid)
        if inbound is None:
            from core.gateway.events import finalize_event

            await finalize_event(session, uid, token, status="processed")
            return
        content = dict(inbound.content or {})
        conversation_id = inbound.conversation_id
        await session.commit()
    # Transaction closed - everything below runs with NO database lock held.
    # If this worker crashes, lease recovery clears the abandoned claim.
    # A per-process lock additionally serializes duplicate deliveries (the
    # PID lock prevents cross-process duplicates).
    async with _EVENT_PROCESS_LOCK:
        started = time.monotonic()
        unified: UnifiedMessage | None = None
        try:
            unified = UnifiedMessage.model_validate(content)
            if unified.type == "text":
                try:
                    await deps.adapters["telegram"].send_typing(unified.chat_id)
                except Exception:
                    log.debug("typing_indicator_failed", event_id=uid)

            reply = await _route(deps, inbound, unified)
        except asyncio.CancelledError:
            # Shutdown/cancellation mid-brain: release the lease (event stays
            # pending) so a later run can process it. No error reply - the
            # message is not lost. Re-raise so cancellation propagates.
            log.warning("process_event.cancelled", event_id=event_id)
            from core.gateway.events import release_event

            async with deps.session_factory() as session:
                await release_event(session, uid, token)
                await session.commit()
            raise
        except Exception:
            log.exception("process_event.failed", event_id=event_id)
            # Terminal failure is deliberate: LLM unavailability is already
            # handled inside _chat_reply (deterministic fallback / notice) and
            # never raises here, so a generic exception signals a defect rather
            # than a transient hiccup. Auto-retrying it would spam the user
            # with repeated error notices; instead we finalize the event and
            # deliver ONE honest error reply. A true crash (no exception
            # handling) leaves the event pending with a live lease, and recovery
            # re-enqueues it once the lease expires.
            from core.gateway.events import finalize_event

            async with deps.session_factory() as session:
                finalized = await finalize_event(session, uid, token, status="failed")
                if finalized and unified is not None:
                    try:
                        await _enqueue_reply(
                            session, conversation_id, unified.chat_id, _ERROR_REPLY, uid
                        )
                    except Exception:
                        log.exception("error_reply_failed", event_id=event_id)
                await session.commit()
        else:
            # TX-2 (short): ATOMIC finalization - the reply/outbox entry, the
            # history compression and the event completion commit together.
            # Finalizing requires our own lease token: a stale worker whose
            # claim expired cannot finalize (zero rows match) and its result
            # is discarded with the rolled-back transaction.
            from core.gateway.events import finalize_event

            async with deps.session_factory() as session:
                finalized = await finalize_event(
                    session, uid, token, status="processed", commit=False
                )
                if not finalized:
                    await session.rollback()
                    log.warning("process_event.claim_expired", event_id=event_id)
                    return
                if not isinstance(reply, AgentTaskAcknowledgement):
                    await _enqueue_reply(session, conversation_id, unified.chat_id, reply, uid)
                try:
                    conversation = await session.get(Conversation, conversation_id)
                    if conversation is not None and conversation.user_id is not None:
                        await summarize_old_turns(
                            session,
                            conversation.user_id,
                            conversation_id,
                            recent_keep=deps.settings.memory_max_messages,
                        )
                    await prune_messages(
                        session,
                        conversation_id,
                        keep=deps.settings.memory_max_messages,
                    )
                except Exception:
                    log.warning("memory.prune_failed", exc_info=True)
                await session.commit()
        # Lightweight latency metric (no message content logged).
        log.info(
            "turn.metrics",
            event_id=event_id,
            total_ms=int((time.monotonic() - started) * 1000),
        )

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
    # SAVEPOINT guard: if two concurrent workers process the same event, the
    # outbox dedupe_key UNIQUE constraint rejects the loser here instead of
    # poisoning the whole session (Phase 01 Task C - no duplicate replies).
    try:
        async with session.begin_nested():
            # Dedupe key carries an ATTEMPT number. Concurrent same-event
            # workers collide on the same key (one reply wins, the loser's
            # SAVEPOINT is rolled back instead of poisoning the session), while
            # a replay of the SAME event (e.g. an expired-lease reclaim after a
            # crash) gets a fresh key rather than tripping the UNIQUE constraint.
            prior = await session.execute(
                select(func.count())
                .select_from(Outbox)
                .where(Outbox.dedupe_key.like(f"reply:{event_id}:%"))
            )
            attempt = (prior.scalar_one() or 0) + 1
            outbound = await inbox.insert_outbound_message(session, conversation_id, text, event_id)
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id=chat_id,
                    payload={"text": text, "_message_id": outbound.id},
                    dedupe_key=f"reply:{event_id}:{attempt}",
                )
            )
            await session.flush()
    except IntegrityError:
        log.info("reply.duplicate_skipped", event_id=str(event_id))


async def _route(deps: Deps, inbound: Message, unified: UnifiedMessage) -> str:
    if unified.type == "command" and unified.command:
        # Commands are fast database operations - one short transaction.
        async with deps.session_factory() as session:
            reply = await _handle_command(deps, session, inbound, unified)
            await session.commit()
        return reply
    if unified.type == "callback":
        return _CALLBACK_REPLY
    if unified.type == "text":
        return await _chat_reply(deps, inbound, unified)
    return _UNSUPPORTED_REPLY


async def _chat_reply(deps: Deps, inbound: Message, unified: UnifiedMessage) -> str:
    """Short-transaction chat pipeline (Phase 01B Task A).

    TX-A performs every fast database operation (preference learning, forget,
    deterministic recall, context assembly) and COMMITS before the LLM call.
    The LLM/tool/network work then runs with NO database lock held; a short
    TX-B records usage afterwards.
    """
    text = unified.text or ""
    registry = build_default_registry(deps.settings.local_timezone)
    deterministic_reply_text: str | None = None
    # D3: what this turn tried to learn, so the storage-ack gate can verify that a
    # fact is durably present for the owner before a "remembered" reply is sent.
    learned: dict[str, str] = {}
    committed_keys: list[str] = []

    # TX-A (short): all fast database work.
    async with deps.session_factory() as session:
        override = await get_setting(session, "llm.mode")
        conversation = await session.get(Conversation, inbound.conversation_id)
        user_id = conversation.user_id if conversation else None

        # Deterministic fact extraction runs BEFORE any LLM call (even if the
        # model later times out, the fact is already persisted). Learning a key
        # explicitly clears its forget tombstone (intentional relearn).
        prefs: dict[str, str] = {}
        try:
            learned = extract_preferences(text)
            if learned and user_id is not None:
                await save_preferences(session, user_id, learned, source_text=text)
                await session.flush()
            if user_id is not None:
                prefs = await load_preferences(session, user_id)
        except Exception:
            log.warning("memory.unavailable", exc_info=True)

        # Phase 02: ingest structured facts + episodic memory for this turn.
        # Rule-based extraction is pure/local (no model call), so it is safe here;
        # the integration layer swallows its own errors, so a memory failure can
        # never break the reply. A future model-assisted extractor must run
        # OUTSIDE this transaction (see docs/PHASE02_INTELLIGENT_MEMORY_PLAN.md).
        if user_id is not None:
            from apps.memory_v2 import ingest_turn

            ingest_stats = await ingest_turn(session, user_id, text, source_message_id=inbound.id)
            committed_keys.extend(k for k in ingest_stats.get("committed_keys", []) if k)

        # Forget intent - handled deterministically, with honest outcomes only.
        forget_target = detect_forget_intent(text)
        if forget_all_requested(text) and user_id is not None:
            deterministic_reply_text = "সব মেমোরি একসাথে মুছে ফেলা যাবে না — নির্দিষ্ট করে বলুন কী ভুলতে চান।"
        elif forget_target is not None and user_id is not None:
            outcome = await forget_fact(session, user_id, forget_target)
            if outcome == "deleted":
                deterministic_reply_text = (
                    "ঠিক আছে, সেই তথ্যটি আমি মুছে ফেলেছি। এখন থেকে আর মনে রাখব না।"
                )
            elif outcome == "suppressed":
                deterministic_reply_text = (
                    "এই বিষয়টি আলাদা করে সংরক্ষিত ছিল না, তবে এখন থেকে আমার সব প্রসঙ্গ থেকে সরিয়ে দিয়েছি।"
                )
            else:
                deterministic_reply_text = (
                    "এমন কোনো তথ্য আমি আলাদা করে মনে রাখিনি, তাই ভুলে যাওয়ার কিছু নেই।"
                )

        # Direct "show me my memory" intent (no LLM round-trip).
        if deterministic_reply_text is None and "মেমোরি দেখাও" in text and user_id is not None:
            deterministic_reply_text = await render_memory_status(deps, session, user_id)

        # Deterministic memory recall - fixed categories, then arbitrary facts.
        # Skipped for compound messages (memory + clock, etc.): a shortcut here
        # would answer only the memory half and silently drop the rest. Compound
        # requests reach the normal pipeline instead.
        if (
            deterministic_reply_text is None
            and user_id is not None
            and not is_compound_request(text)
        ):
            category = detect_memory_query(text)
            if category is not None:
                ground_truth = await answer_memory_query(
                    session, user_id, inbound.conversation_id, category
                )
                if ground_truth is not None:
                    deterministic_reply_text = ground_truth
            if deterministic_reply_text is None and is_recall_query(text):
                general_fact = await find_fact_answer(session, user_id, text)
                if general_fact is not None:
                    deterministic_reply_text = general_fact
                # A direct personal-fact question with no stored fact and no
                # tombstone gets an honest refusal - it must NOT fall through
                # to an LLM that could fabricate an answer.
                elif personal_fact_query(text) is not None:
                    deterministic_reply_text = (
                        "এই তথ্যটি এখনো আমার জানা নেই। একবার বলে দিলে আমি মনে রাখব।"
                    )

        # Deterministic LOCAL fast-path (clock / arithmetic) — answered with NO
        # LLM inference and NO RAG retrieval. The clock is read at execution
        # time, so consecutive requests always return their own fresh value
        # (Phase 01B time-routing hotfix). Pure-local, safe inside this TX.
        if deterministic_reply_text is None:
            local_fast = await deterministic_local_answer(text, registry)
            if local_fast is not None:
                deterministic_reply_text = local_fast

        # Assemble context: [Profile] + [RAG] + [Recent]. Skipped entirely when a
        # deterministic answer already applies (time/arithmetic/memory) so an
        # unambiguous clock or arithmetic query performs NO RAG retrieval and NO
        # LLM inference (Phase 01B time-routing hotfix).
        recent: list[dict[str, Any]] = []
        context_block = ""
        if deterministic_reply_text is None:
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
        await session.commit()
    # TX-A closed - the LLM call below holds NO database lock.

    # Phase 02B: bounded LLM-assisted extraction. Gated inside the helper to
    # first-person statements the rule extractor could not read (e.g. Romanized
    # Bengali), and it opens its own short session, so no model call ever happens
    # inside a write transaction.
    if user_id is not None and unified.type == "text":
        from apps.memory_v2 import llm_assist_ingest

        llm_stats = await llm_assist_ingest(deps, user_id, text, source_message_id=inbound.id)
        committed_keys.extend(k for k in llm_stats.get("committed_keys", []) if k)

    if deterministic_reply_text is not None:
        return deterministic_reply_text

    # Deterministic tool fast-path (Phase 01B performance gate): unambiguous
    # weather-with-location is answered WITHOUT any LLM inference. (Clock and
    # arithmetic are handled earlier, inside TX-A.) Ambiguous or compound
    # requests still fall through to the normal agent pipeline.
    fast = await deterministic_tool_answer(text, registry)
    if fast is not None:
        return fast

    # File-producing agent tasks run in the background so polling can continue.
    # Disabled or non-matching requests retain the existing Hermes/chat fallthrough.
    if _task_intent(text) and agent_task_enabled(deps):
        schedule_agent_task(deps, unified.chat_id, text)
        return AgentTaskAcknowledgement(TASK_ACK)

    # Hermes integration (owner-approved): when the bridge is configured,
    # route the smart path through Hermes → bridge → Token Harbor.
    # Falls open to the existing chat_with_tools path on any failure.
    bridge_configured = bool(os.environ.get("SAHAYAK_BRIDGE_TOKEN"))
    if bridge_configured:
        try:
            from apps.hermes_integration import HermesBridgeConfig, HermesIntegration

            hi = HermesIntegration(deps, HermesBridgeConfig.from_env())
            hermes_reply = await hi.smart_reply(text)
            if hermes_reply:
                return hermes_reply
        except Exception:
            log.warning("hermes.integration_failed", exc_info=True)
        # Fall through to chat_with_tools if Hermes fails or returns empty

    messages = [{"role": "system", "content": render_system_prompt(deps.settings)}, *recent]
    if context_block:
        messages[0]["content"] += "\n\n" + context_block
    messages[0]["content"] += "\n\n" + registry.protocol_prompt()

    try:
        result = await chat_with_tools(deps.llm, registry, messages, mode_override=override)
    except LLMUnavailable:
        # Safety-net: never surface the test-only FakeLLM echo to a user.
        log.warning("chat.deterministic_fallback", reason=deps.llm.last_error)
        async with deps.session_factory() as session:
            fallback = await deterministic_recall_answer(
                session, user_id, inbound.conversation_id, text
            ) or await deterministic_tool_answer(text, registry)
        if fallback:
            return fallback
        return _OLLAMA_DOWN_NOTICE

    # TX-B (short): record token usage.
    async with deps.session_factory() as session:
        await _record_usage(session, result)
        await session.commit()

    reply = result.text
    # D3 gate: a storage acknowledgement is only honest when a fact is actually
    # present in the store for this owner+key. The model is never trusted as proof
    # of storage; when the deterministic commit did not land, the false ack is
    # replaced with an honest notice.
    if _STORAGE_ACK_RE.search(reply) and not await _storage_verified(
        deps, user_id, learned, committed_keys
    ):
        log.warning("chat.storage_ack_without_commit", event_id=str(inbound.id))
        return _MEMORY_NOT_STORED_NOTICE
    return reply


async def _storage_verified(
    deps: Deps,
    user_id: object | None,
    learned: dict[str, str],
    committed_keys: list[str],
) -> bool:
    """True when a fact from THIS turn is durably present for the owner+key (D3).

    Reads back from the stores rather than trusting an in-memory counter: the
    legacy profile is checked for the keys ``save_preferences`` wrote and the
    structured store for the canonical keys ``ingest_turn`` reported committing.
    Any failure to verify is treated as "not stored" (fail closed).
    """
    if user_id is None:
        return False
    legacy_keys = [key for key, value in learned.items() if value]
    structured_keys = [key for key in committed_keys if key]
    try:
        async with deps.session_factory() as session:
            if structured_keys:
                found = await session.scalar(
                    select(func.count())
                    .select_from(MemoryFact)
                    .where(
                        MemoryFact.user_id == user_id,
                        MemoryFact.status == ACTIVE,
                        MemoryFact.key.in_(structured_keys),
                    )
                )
                if found:
                    return True
            if legacy_keys:
                # QA LOW-MED fix: key existence alone could satisfy verification
                # from a PRE-EXISTING row; require this turn's value as well.
                legacy_values = list({value for value in learned.values() if value})
                found = await session.scalar(
                    select(func.count())
                    .select_from(UserPreference)
                    .where(
                        UserPreference.user_id == user_id,
                        UserPreference.key.in_(legacy_keys),
                        UserPreference.value.in_(legacy_values),
                    )
                )
                if found:
                    return True
    except Exception:
        log.warning("chat.commit_verify_failed", exc_info=True)
        return False
    return False


async def _handle_command(
    deps: Deps, session: AsyncSession, inbound: Message, unified: UnifiedMessage
) -> str:
    command = unified.command or ""
    args = unified.command_args or []

    if command == "start":
        return f"স্বাগতম! আমি সহায়ক — {deps.settings.owner_name}-এর ব্যক্তিগত AI সহকারী। এখন কথা বলতে পারেন; /help দেখুন।"
    if command == "help":
        return _HELP
    if command == "task":
        task_text = " ".join(args).strip()
        if not task_text:
            return _TASK_USAGE
        if not agent_task_enabled(deps):
            return _TASK_DISABLED_REPLY
        schedule_agent_task(deps, unified.chat_id, task_text)
        return AgentTaskAcknowledgement(TASK_ACK)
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
