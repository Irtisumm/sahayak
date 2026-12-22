"""End-to-end clarification conversation through the real Telegram pipeline.

Drives SIMULATED Telegram updates through gateway.ingest -> process_event ->
handlers._chat_reply -> outbox -> captured sendMessage, using the same
LifecycleHarness as the lifecycle regression gates (no bot, no network).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from apps import clarifications, natural_language
from apps.integration_demo import LifecycleHarness
from apps.worker import handlers

_CLARIFY_REPLY = (
    "শুরু করার আগে কয়েকটা বিষয় স্পষ্ট করি:\n"
    "১) রিপোর্ট কোন ভাষায় চান? ক) বাংলা খ) ইংরেজি\n"
    "২) ডেলিভারি ফরম্যাট? ক) PDF খ) Excel+PDF\n"
    "৩) কতটি বিশ্ববিদ্যালয়? ক) ১০ খ) ১৫\n"
    "[CLARIFY] জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে Cybersecurity গবেষণা রিপোর্ট"
)


def _script_chat(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    async def fake_chat_with_tools(*_args, **_kwargs) -> SimpleNamespace:
        return SimpleNamespace(
            text=text,
            input_tokens=1,
            output_tokens=1,
            requests=1,
            tool_names=(),
            stop_reason="stop",
            usage={},
        )

    monkeypatch.setattr(handlers, "chat_with_tools", fake_chat_with_tools)


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> AsyncIterator[LifecycleHarness]:
    instance = LifecycleHarness(tmp_path / "clarify.db")
    await instance.start()
    try:
        yield instance
    finally:
        await instance.close()


async def test_clarify_then_answer_resumes_task_after_restart(
    harness: LifecycleHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script_chat(monkeypatch, _CLARIFY_REPLY)
    scheduled: list[str] = []
    monkeypatch.setattr(natural_language.agent_tasks, "agent_task_enabled", lambda _d: True)
    monkeypatch.setattr(
        natural_language.agent_tasks,
        "schedule_agent_task",
        lambda _d, _chat, prompt: scheduled.append(prompt),
    )

    first = await harness.send("জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট বানাও")
    assert first.replies, "clarifying questions should be delivered"
    assert "[CLARIFY]" not in first.replies[-1]
    assert "কোন ভাষায়" in first.replies[-1]
    pending = await clarifications.load_pending(harness.deps, harness.owner_telegram_id)
    assert pending is not None and len(pending.questions) == 3
    assert scheduled == []

    # Simulated restart: close the harness and start a fresh one on the same DB.
    db_path = harness.db_path
    await harness.close()
    restarted = LifecycleHarness(db_path)
    await restarted.start(reset_schema=False)
    try:
        pending_after = await clarifications.load_pending(
            restarted.deps, restarted.owner_telegram_id
        )
        assert pending_after is not None, "pending clarification must survive restart"

        _script_chat(monkeypatch, "ধন্যবাদ!")
        answer = await restarted.send("ইংরেজি, Excel+PDF, ১৫টি বিশ্ববিদ্যালয়")
        # 2026-12-22: the resume path no longer sends its own reply — the task
        # launcher's durable acknowledgement is the single owner-visible ack.
        assert answer.replies == []
        assert scheduled and "ইংরেজি, Excel+PDF" in scheduled[0]
        assert "গবেষণা রিপোর্ট" in scheduled[0]
        assert (
            await clarifications.load_pending(restarted.deps, restarted.owner_telegram_id) is None
        )
    finally:
        await restarted.close()


async def test_unrelated_message_keeps_pending_clarification(
    harness: LifecycleHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script_chat(monkeypatch, _CLARIFY_REPLY)
    await harness.send("জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট বানাও")
    assert await clarifications.load_pending(harness.deps, harness.owner_telegram_id) is not None

    _script_chat(monkeypatch, "আপনাকে স্বাগতম!")
    turn = await harness.send("ধন্যবাদ")
    assert turn.replies == ["আপনাকে স্বাগতম!"]
    assert await clarifications.load_pending(harness.deps, harness.owner_telegram_id) is not None


async def test_new_task_message_clears_pending_without_answering(
    harness: LifecycleHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script_chat(monkeypatch, _CLARIFY_REPLY)
    await harness.send("জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট বানাও")
    assert await clarifications.load_pending(harness.deps, harness.owner_telegram_id) is not None

    _script_chat(monkeypatch, "নতুন কাজের জন্য প্রস্তুত।")
    turn = await harness.send("নতুন কাজ: আমার দোকানের জন্য একটা ইনভয়েস বানাও")
    assert turn.replies
    assert await clarifications.load_pending(harness.deps, harness.owner_telegram_id) is None
