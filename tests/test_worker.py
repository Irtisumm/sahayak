"""Worker handlers: process_event routing, commands, short-term memory, LLM fallback."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from apps.worker import handlers
from core.db.models import Conversation, Event, Message, Outbox, Setting, User
from core.memory.short_term import load_recent
from core.models.llm_router import LLMClient, LLMUnavailable
from tests.conftest import SpyingQueue, bootstrap_owner


def _owner_message(text: str) -> dict:
    message_id = next(_message_id)
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": 1700000000,
            "text": text,
        },
    }


_message_id = count(1)


async def _outbox_text(deps) -> str:
    async with deps.session_factory() as session:
        row = await session.scalar(select(Outbox).order_by(Outbox.id.desc()))
        return "" if row is None else (row.payload or {}).get("text", "")


async def _ingest_and_process(deps, text: str) -> None:
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)
    await deps.gateway.ingest("telegram", _owner_message(text))
    event_id = spy.enqueued[0][1]["event_id"]
    await handlers.process_event(deps, event_id=event_id)


async def test_process_event_text_replies_with_fake(fake_deps) -> None:
    deps = fake_deps
    await _ingest_and_process(deps, "হ্যালো")

    reply = await _outbox_text(deps)
    assert "[fake]" in reply
    assert "হ্যালো" in reply

    async with deps.session_factory() as session:
        events = await session.scalar(select(Event))
        messages = (await session.execute(select(Message))).scalars().all()
    assert events is not None
    assert {m.direction for m in messages} == {"in", "out"}


async def test_process_event_is_idempotent(fake_deps) -> None:
    deps = fake_deps
    spy = SpyingQueue()
    deps.queue = spy
    await bootstrap_owner(deps)
    await deps.gateway.ingest("telegram", _owner_message("হ্যালো"))
    event_id = spy.enqueued[0][1]["event_id"]

    await handlers.process_event(deps, event_id=event_id)
    await handlers.process_event(deps, event_id=event_id)

    async with deps.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Outbox))
    assert count == 1


async def test_long_inference_does_not_block_unrelated_conversation(fake_deps, monkeypatch) -> None:
    """A slow LLM turn must not serialize the InlineQueue behind a global lock."""
    deps = fake_deps
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def fake_route(_deps, inbound, _unified):
        if (inbound.text or "") == "slow":
            slow_started.set()
            await release_slow.wait()
            return "slow"
        return "fast"

    monkeypatch.setattr(handlers, "_route", fake_route)

    await bootstrap_owner(deps)
    async with deps.session_factory() as session:
        user_id = await session.scalar(select(User.id).where(User.role == "owner"))
        slow_conversation = Conversation(channel="telegram", chat_id="12345", user_id=user_id)
        fast_conversation = Conversation(channel="telegram", chat_id="67890", user_id=user_id)
        session.add_all([slow_conversation, fast_conversation])
        await session.flush()
        slow_conversation_id = slow_conversation.id
        fast_conversation_id = fast_conversation.id

    async def make_event(text: str, conversation_id, chat_id: str) -> Event:
        async with deps.session_factory() as session:
            event = Event(
                channel="telegram",
                channel_message_id=f"{chat_id}:{text}",
                payload={"text": text},
            )
            session.add(event)
            await session.flush()
            message = Message(
                conversation_id=conversation_id,
                direction="in",
                role="user",
                text=text,
                content={
                    "id": f"{chat_id}:{text}",
                    "channel": "telegram",
                    "channel_message_id": f"{chat_id}:{text}",
                    "chat_id": chat_id,
                    "sender": {"channel_user_id": chat_id, "display_name": "Test"},
                    "type": "text",
                    "text": text,
                    "attachments": [],
                    "reply_to": None,
                    "command": None,
                    "command_args": [],
                    "callback_data": None,
                    "received_at": datetime.now(UTC).isoformat(),
                },
                event_id=event.id,
            )
            session.add(message)
            await session.commit()
            return event

    slow_event = await make_event("slow", slow_conversation_id, "12345")
    fast_event = await make_event("fast", fast_conversation_id, "67890")
    slow_task = asyncio.create_task(handlers.process_event(deps, event_id=str(slow_event.id)))
    await asyncio.wait_for(slow_started.wait(), timeout=1)
    fast_task = asyncio.create_task(handlers.process_event(deps, event_id=str(fast_event.id)))
    await asyncio.wait_for(asyncio.shield(fast_task), timeout=1)
    release_slow.set()
    await asyncio.wait_for(slow_task, timeout=1)
    assert handlers._CONVERSATION_GATES == {}


async def test_same_conversation_turns_are_fifo_and_gate_cleans_up(fake_deps, monkeypatch) -> None:
    """Turns in one conversation serialize FIFO; the gate is freed afterwards."""
    deps = fake_deps
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def fake_route(_deps, inbound, _unified):
        text = inbound.text or ""
        order.append(text)
        if text == "first":
            first_started.set()
            await release_first.wait()
        return text

    monkeypatch.setattr(handlers, "_route", fake_route)
    await bootstrap_owner(deps)
    async with deps.session_factory() as session:
        user_id = await session.scalar(select(User.id).where(User.role == "owner"))
        conversation = Conversation(channel="telegram", chat_id="12345", user_id=user_id)
        session.add(conversation)
        await session.flush()
        conversation_id = conversation.id

    async def make_event(text: str) -> Event:
        async with deps.session_factory() as session:
            event = Event(channel="telegram", channel_message_id=text, payload={"text": text})
            session.add(event)
            await session.flush()
            message = Message(
                conversation_id=conversation_id,
                direction="in",
                role="user",
                text=text,
                content={
                    "id": text,
                    "channel": "telegram",
                    "channel_message_id": text,
                    "chat_id": "12345",
                    "sender": {"channel_user_id": "12345", "display_name": "Test"},
                    "type": "text",
                    "text": text,
                    "attachments": [],
                    "reply_to": None,
                    "command": None,
                    "command_args": [],
                    "callback_data": None,
                    "received_at": datetime.now(UTC).isoformat(),
                },
                event_id=event.id,
            )
            session.add(message)
            await session.commit()
            return event

    first_event = await make_event("first")
    second_event = await make_event("second")
    first_task = asyncio.create_task(handlers.process_event(deps, event_id=str(first_event.id)))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    second_task = asyncio.create_task(handlers.process_event(deps, event_id=str(second_event.id)))
    deadline = asyncio.get_running_loop().time() + 1
    while asyncio.get_running_loop().time() < deadline:
        if any(gate.users >= 2 for gate in handlers._CONVERSATION_GATES.values()):
            break
        await asyncio.sleep(0.01)
    assert any(gate.users >= 2 for gate in handlers._CONVERSATION_GATES.values())
    assert order == ["first"]

    release_first.set()
    await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=2)
    assert order == ["first", "second"]
    assert handlers._CONVERSATION_GATES == {}


async def test_hermes_task_route_schedules_background_task(fake_deps, monkeypatch) -> None:
    """A model-selected Hermes task route schedules work and skips normal reply."""
    from apps import hermes_integration

    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "test-token")
    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        handlers,
        "schedule_agent_task",
        lambda deps, chat_id, text: scheduled.append((chat_id, text)),
    )

    class HermesTaskRoute:
        """Duck-typed marker: class name matches even if the real class changes."""

    async def fake_smart_reply(self, text):
        return HermesTaskRoute()

    monkeypatch.setattr(hermes_integration.HermesIntegration, "smart_reply", fake_smart_reply)
    text = "please investigate this matter thoroughly"
    await _ingest_and_process(fake_deps, text)

    assert scheduled == [("12345", text)]
    assert await _outbox_text(fake_deps) == ""


async def test_hermes_tool_route_falls_through_without_second_classifier(
    fake_deps, monkeypatch
) -> None:
    """HermesToolRoute uses chat_with_tools once, with no extra Hermes call."""
    from apps import hermes_integration

    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "test-token")
    smart_calls: list[str] = []
    chat_calls: list[list[dict]] = []

    class HermesToolRoute:
        """Duck-typed marker: class name matches even if the real class is absent."""

    async def fake_smart_reply(self, text):
        smart_calls.append(text)
        return HermesToolRoute()

    async def fake_chat_with_tools(llm, registry, messages, **kwargs):
        chat_calls.append(messages)
        return SimpleNamespace(text="registry tool reply", input_tokens=2, output_tokens=3)

    monkeypatch.setattr(hermes_integration.HermesIntegration, "smart_reply", fake_smart_reply)
    monkeypatch.setattr(handlers, "chat_with_tools", fake_chat_with_tools)

    await _ingest_and_process(fake_deps, "please look into this for me")

    assert len(smart_calls) == 1
    assert len(chat_calls) == 1
    assert await _outbox_text(fake_deps) == "registry tool reply"


async def test_hermes_string_reply_returns_without_registry_call(fake_deps, monkeypatch) -> None:
    """A plain string reply is delivered directly, with no registry call."""
    from apps import hermes_integration

    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "test-token")

    async def fake_smart_reply(self, text):
        return "সরাসরি উত্তর"

    async def fail_chat_with_tools(*args, **kwargs):
        raise AssertionError("chat_with_tools must not run for a direct reply")

    monkeypatch.setattr(hermes_integration.HermesIntegration, "smart_reply", fake_smart_reply)
    monkeypatch.setattr(handlers, "chat_with_tools", fail_chat_with_tools)

    await _ingest_and_process(fake_deps, "how are you doing today")

    assert await _outbox_text(fake_deps) == "সরাসরি উত্তর"


async def test_deterministic_calculator_precedes_hermes_routing(fake_deps, monkeypatch) -> None:
    """Clock/calculator/memory fast paths never reach model routing."""
    from apps import hermes_integration

    monkeypatch.setenv("SAHAYAK_BRIDGE_TOKEN", "test-token")

    async def fail_smart_reply(self, text):
        raise AssertionError("model routing must not run for deterministic requests")

    monkeypatch.setattr(hermes_integration.HermesIntegration, "smart_reply", fail_smart_reply)

    await _ingest_and_process(fake_deps, "123 * 456 কত?")

    assert "56088" in await _outbox_text(fake_deps)


def test_hermes_route_kind_is_defensive() -> None:
    class HermesTaskRoute:
        pass

    class HermesToolRoute:
        pass

    class MarkedRoute:
        route_kind = "hermes_tool"

    assert handlers._hermes_route_kind(HermesTaskRoute()) == "task"
    assert handlers._hermes_route_kind(HermesToolRoute()) == "tool"
    assert handlers._hermes_route_kind(MarkedRoute()) == "tool"
    assert handlers._hermes_route_kind("hello") == "reply"
    assert handlers._hermes_route_kind("   ") == "empty"
    assert handlers._hermes_route_kind(None) == "empty"
    assert handlers._hermes_route_kind(object()) == "unknown"


def test_system_prompt_reports_real_hermes_capabilities() -> None:
    prompt = handlers.render_system_prompt(type("Settings", (), {"owner_name": "মালিক"})())
    assert "Hermes worker" in prompt
    assert "source URL" in prompt
    assert "শেখার পথে" not in prompt


COMMANDS = [
    ("/start", "স্বাগতম"),
    ("/help", "/help"),
    ("/status", "সহায়ক v"),
    ("/reset", "নতুন করে"),
    ("/blah", "এই কমান্ডটি চিনি না"),
]


async def test_commands_reply_in_bengali(fake_deps) -> None:
    for command, expected in COMMANDS:
        deps = fake_deps
        await _ingest_and_process(deps, command)
        assert expected in await _outbox_text(deps), command


async def test_model_command_persists(fake_deps) -> None:
    deps = fake_deps
    await _ingest_and_process(deps, "/model cloud")
    async with deps.session_factory() as session:
        row = await session.get(Setting, "llm.mode")
    assert row is not None
    assert row.value == "cloud"


async def test_short_term_memory_limit_and_reset(fake_deps) -> None:
    deps = fake_deps
    async with deps.session_factory() as session:
        user = User(display_name="o", role="owner")
        session.add(user)
        await session.flush()
        conversation = Conversation(channel="telegram", chat_id="1", user_id=user.id)
        session.add(conversation)
        await session.flush()
        base = datetime.now(UTC).replace(tzinfo=None)
        for i in range(5):
            session.add(
                Message(
                    conversation_id=conversation.id,
                    direction="in" if i % 2 == 0 else "out",
                    role="user" if i % 2 == 0 else "assistant",
                    text=f"m{i}",
                    created_at=base + timedelta(seconds=i),
                )
            )
        await session.commit()

        recent = await load_recent(session, conversation.id, limit=3)
        assert [m["content"] for m in recent] == ["m2", "m3", "m4"]

        reset_at = base + timedelta(seconds=2.5)
        recent_after = await load_recent(
            session, conversation.id, limit=10, context_reset_at=reset_at
        )
        assert [m["content"] for m in recent_after] == ["m3", "m4"]


async def test_live_mode_raises_llm_unavailable_not_fake(settings) -> None:
    """Live (auto) mode must NEVER return the ``[fake]`` echo to a user."""
    overridden = settings.model_copy(
        update={"llm_mode": "auto", "llm_model_cloud": None, "openrouter_api_key": ""}
    )
    client = LLMClient(overridden)

    async def _false() -> bool:
        return False

    client._local_available = _false  # type: ignore[method-assign]

    with pytest.raises(LLMUnavailable):
        await client.complete("fast", [{"role": "user", "content": "হ্যালো"}])


async def test_process_event_rejects_non_uuid(fake_deps) -> None:
    # Must not raise on an invalid id.
    await handlers.process_event(fake_deps, event_id="not-a-uuid")
    await handlers.process_event(fake_deps, event_id=str(uuid.uuid4()))
