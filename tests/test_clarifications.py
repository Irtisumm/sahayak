"""Durable pending-clarification tests (WS3, 2026-12-20)."""

from __future__ import annotations

import time
from typing import Any

from apps import clarifications, natural_language
from tests.conftest import OWNER_ID  # type: ignore[attr-defined]

_REPLY = (
    "কয়েকটা বিষয় স্পষ্ট করে নিই:\n"
    "১) রিপোর্টটি কোন ভাষায় চান? ক) বাংলা খ) ইংরেজি (সুপারিশ: বাংলা)\n"
    "২) কতটি বিশ্ববিদ্যালয়? ক) ১০ খ) ১৫ (সুপারিশ: ১৫)\n"
    "৩) ডেলিভারি ফরম্যাট? ক) PDF খ) Excel+PDF (সুপারিশ: Excel+PDF)\n"
    "[CLARIFY] জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে Cybersecurity মাস্টার্স গবেষণা"
)


def test_extract_marker_and_questions() -> None:
    clean, intent = clarifications.extract_marker(_REPLY)
    assert intent is not None and "গবেষণা" in intent
    assert "[CLARIFY]" not in clean
    questions = clarifications.extract_questions(clean)
    assert len(questions) == 3
    assert any("ভাষায়" in q for q in questions)


def test_extract_marker_absent_returns_reply_unchanged() -> None:
    clean, intent = clarifications.extract_marker("সাধারণ উত্তর।")
    assert clean == "সাধারণ উত্তর।"
    assert intent is None


def test_compose_resumed_prompt_carries_answers() -> None:
    prompt = clarifications.compose_resumed_prompt("গবেষণা করো", ("ভাষা?", "ফরম্যাট?"), "ইংরেজি, PDF")
    assert "গবেষণা করো" in prompt
    assert "ইংরেজি, PDF" in prompt
    assert "do not ask the same questions again" in prompt


async def test_save_load_clear_roundtrip(fake_deps: Any) -> None:
    saved = await clarifications.save_pending(fake_deps, OWNER_ID, "কাজ করো", ("প্রশ্ন ১?", "প্রশ্ন ২?"))
    assert saved.intent == "কাজ করো"
    loaded = await clarifications.load_pending(fake_deps, OWNER_ID)
    assert loaded is not None
    assert loaded.questions == ("প্রশ্ন ১?", "প্রশ্ন ২?")
    assert await clarifications.clear_pending(fake_deps, OWNER_ID) is True
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is None


async def test_expired_pending_is_dropped(fake_deps: Any) -> None:
    record = await clarifications.save_pending(fake_deps, OWNER_ID, "কাজ", ("প্রশ্ন?",))
    assert record.expires_at > time.time()
    # Force an expired timestamp directly on the stored row.
    async with fake_deps.session_factory() as session:
        from core.db.models import Setting

        row = await session.get(Setting, clarifications._key(OWNER_ID))
        assert row is not None
        row.value = {**row.value, "expires_at": time.time() - 5}
        await session.commit()
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is None


async def test_maybe_capture_persists_pending(fake_deps: Any) -> None:
    cleaned = await clarifications.maybe_capture(fake_deps, OWNER_ID, "বড় কাজ করো", _REPLY)
    assert "[CLARIFY]" not in cleaned
    pending = await clarifications.load_pending(fake_deps, OWNER_ID)
    assert pending is not None
    assert pending.intent == "বড় কাজ করো"
    assert len(pending.questions) == 3


async def test_reply_after_clarification_resumes_task(fake_deps: Any, monkeypatch: Any) -> None:
    await clarifications.save_pending(fake_deps, OWNER_ID, "গবেষণা রিপোর্ট করো", ("ভাষা?", "ফরম্যাট?"))
    scheduled: list[tuple[str, str]] = []

    def fake_enabled(_deps: Any) -> bool:
        return True

    def fake_schedule(_deps: Any, chat_id: str, prompt: str) -> None:
        scheduled.append((chat_id, prompt))

    monkeypatch.setattr(natural_language.agent_tasks, "agent_task_enabled", fake_enabled)
    monkeypatch.setattr(natural_language.agent_tasks, "schedule_agent_task", fake_schedule)

    reply = await natural_language.handle_owner_text(fake_deps, OWNER_ID, "ইংরেজি, Excel+PDF")
    assert reply == natural_language.agent_tasks.TASK_ACK
    assert scheduled and scheduled[0][0] == OWNER_ID
    assert "ইংরেজি, Excel+PDF" in scheduled[0][1]
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is None


async def test_cancel_word_clears_clarification_without_task(
    fake_deps: Any, monkeypatch: Any
) -> None:
    await clarifications.save_pending(fake_deps, OWNER_ID, "কাজ", ("প্রশ্ন?",))
    scheduled: list[str] = []
    monkeypatch.setattr(
        natural_language.agent_tasks, "schedule_agent_task", lambda *a, **k: scheduled.append("x")
    )
    reply = await natural_language.handle_owner_text(fake_deps, OWNER_ID, "বাতিল")
    assert reply is not None and "বাতিল" in reply
    assert not scheduled
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is None
