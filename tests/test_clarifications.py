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


def _pending() -> clarifications.PendingClarification:
    return clarifications.PendingClarification(
        intent="জার্মানির ১৫টি বিশ্ববিদ্যালয় নিয়ে গবেষণা রিপোর্ট",
        questions=("কোন ভাষায়?", "কতটি বিশ্ববিদ্যালয়?", "ডেলিভারি ফরম্যাট?"),
        created_at=0.0,
        expires_at=time.time() + 3600,
    )


def test_classify_reply_kinds() -> None:
    pending = _pending()
    assert clarifications.classify_reply("ইংরেজি, Excel+PDF", pending) == "answer"
    assert clarifications.classify_reply("বাতিল", pending) == "cancel"
    assert clarifications.classify_reply("নতুন কাজ: একটা ওয়েবসাইট বানাও", pending) == "new_task"
    assert clarifications.classify_reply("আসলে বাংলায় চাই", pending) == "correction"
    assert clarifications.classify_reply("ধন্যবাদ", pending) == "unrelated"
    # A long imperative request unrelated to the pending task is a new task.
    long_new = (
        "একটা সম্পূর্ণ নতুন কাজ করো: আমার দোকানের জন্য একটি ইনভেন্টরি ম্যানেজমেন্ট "
        "অ্যাপ্লিকেশন তৈরি করো এবং একটি PDF রিপোর্ট জেনারেট করো"
    )
    assert clarifications.classify_reply(long_new, pending) == "new_task"


def test_bengali_word_boundaries_prevent_false_matches() -> None:
    # 'না' inside 'তুলনা' and 'থাক' inside 'থাকবে' must not match whole words.
    assert not clarifications.is_cancel("১৫টি বিশ্ববিদ্যালয় থাকবে")
    assert clarifications.is_cancel("থাক")
    assert not natural_language._contains("দুইটা অফার তুলনা করো", natural_language._REJECT)
    assert natural_language._contains("না, করো না", natural_language._REJECT)
    assert natural_language._contains("ঠিক আছে", natural_language._APPROVE)


async def test_unrelated_message_keeps_pending(fake_deps: Any, monkeypatch: Any) -> None:
    await clarifications.save_pending(fake_deps, OWNER_ID, "গবেষণা রিপোর্ট", ("ভাষা?",))
    scheduled: list[str] = []
    monkeypatch.setattr(
        natural_language.agent_tasks, "schedule_agent_task", lambda *a, **k: scheduled.append("x")
    )
    reply = await natural_language.handle_owner_text(fake_deps, OWNER_ID, "ধন্যবাদ")
    assert reply is None
    assert not scheduled
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is not None


async def test_new_task_clears_pending_without_resuming(fake_deps: Any, monkeypatch: Any) -> None:
    await clarifications.save_pending(fake_deps, OWNER_ID, "গবেষণা রিপোর্ট", ("ভাষা?",))
    scheduled: list[str] = []
    monkeypatch.setattr(
        natural_language.agent_tasks, "schedule_agent_task", lambda *a, **k: scheduled.append("x")
    )
    reply = await natural_language.handle_owner_text(fake_deps, OWNER_ID, "নতুন কাজ: একটা ওয়েবসাইট বানাও")
    assert reply is None
    assert not scheduled
    assert await clarifications.load_pending(fake_deps, OWNER_ID) is None


async def test_correction_resumes_with_correction_note(fake_deps: Any, monkeypatch: Any) -> None:
    await clarifications.save_pending(fake_deps, OWNER_ID, "গবেষণা রিপোর্ট", ("ভাষা?",))
    scheduled: list[str] = []
    monkeypatch.setattr(natural_language.agent_tasks, "agent_task_enabled", lambda _d: True)
    monkeypatch.setattr(
        natural_language.agent_tasks,
        "schedule_agent_task",
        lambda _d, _c, prompt: scheduled.append(prompt),
    )
    reply = await natural_language.handle_owner_text(fake_deps, OWNER_ID, "আসলে ইংরেজি নয়, বাংলায় চাই")
    assert reply == natural_language.agent_tasks.TASK_ACK
    assert scheduled and "correction" in scheduled[0]
    assert "বাংলায় চাই" in scheduled[0]


async def test_pending_clarification_survives_restart(tmp_path: Any) -> None:
    from core.config import Settings
    from core.db.session import create_all
    from core.deps import Deps
    from tests.conftest import SECRET, TOKEN  # type: ignore[attr-defined]

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}",
        queue_backend="inline",
        llm_mode="fake",
        telegram_bot_token=TOKEN,
        telegram_webhook_secret=SECRET,
        owner_telegram_id=OWNER_ID,
        owner_name="টেস্ট",
        _env_file=None,
    )
    first = Deps(settings)
    await create_all(first.session_factory)
    await clarifications.save_pending(first, OWNER_ID, "গবেষণা রিপোর্ট", ("ভাষা?",))
    # A fresh process / engine on the same SQLite file sees the pending state.
    second = Deps(settings)
    loaded = await clarifications.load_pending(second, OWNER_ID)
    assert loaded is not None
    assert loaded.intent == "গবেষণা রিপোর্ট"
    assert loaded.questions == ("ভাষা?",)
