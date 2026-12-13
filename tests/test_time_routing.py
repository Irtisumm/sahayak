"""Phase 01B time-routing hotfix regression tests.

Locks down the production failure (2026-12-13): "এখন কয়টা বাজে?" written with
the BASE+NUKTA spelling of য় bypassed the deterministic time hint and was
answered by the LLM, which fabricated a Bengali 12-hour rendering. These tests
assert that every listed clock variant now routes deterministically, reads a
fresh clock, and never calls the LLM.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.bridge import deterministic_local_answer
from apps.memory import detect_memory_query
from apps.worker import handlers
from core.agent.executor import fold_bengali, realtime_hint
from core.db.models import Conversation, Event, Message, User
from core.deps import Deps
from core.tools.builtin import format_local_time
from core.tools.registry import build_default_registry
from tests.conftest import bootstrap_owner

TZ = "Asia/Dhaka"
YYA = "\u09df"  # precomposed য়
NUKTA = "\u09af\u09bc"  # base য + nukta ়
_TIME_RE = re.compile(r"সময়: (\d{2}):(\d{2}) \(")
_PERIOD_WORDS = ["রাত", "ভোর", "সকাল", "দুপুর", "বিকাল", "বিকেল", "সন্ধ্যা"]


def _both_forms(bn: str) -> list[str]:
    """Return the phrase in both the precomposed and the nukta spelling."""
    pre = bn.replace(NUKTA, YYA)  # force precomposed
    return [pre, pre.replace(YYA, NUKTA)]


# The owner's required variants (built explicitly so editor encoding can't skew them).
BN_PHRASES = [
    "এখন কয়টা বাজে?",
    "এখন কটা বাজে?",
    "এখন কতটা বাজে?",
    "এখন কত বাজে?",
    "এখন সময় কত?",
    "বর্তমান সময় কত?",
    "কয়টায়?",
]
EN_PHRASES = [
    "What time is it?",
    "What's the time?",
    "What is the time?",
    "Tell me the time",
    "Current time?",
]
# Reviewer-found false negatives (independent QA, 2026-12-13) - must route now.
REVIEWER_MISSES = [
    "এখন কত সময়?",
    "সময় বলুন",
    "বাজে কত?",
    "টাইম কত?",
]


def _time_variants() -> list[str]:
    out: list[str] = []
    for phrase in BN_PHRASES:
        out.extend(_both_forms(phrase))
    out.extend(EN_PHRASES)
    out.extend(REVIEWER_MISSES)
    return out


def test_zero_width_joiner_inside_nukta_pair_still_folds() -> None:
    """Reviewer finding: a ZWJ between base য and nukta ় blocked the fold."""
    # য + ZWJ + ় (nukta) + টা: the ZWJ sits between the base and the nukta.
    broken = "এখন ক\u09af\u200d\u09bcটা বাজে?"
    assert realtime_hint(broken) == "get_current_time"


# ── Task B: routing coverage ────────────────────────────────────────────────


@pytest.mark.parametrize("phrase", _time_variants())
def test_every_clock_variant_routes_deterministically(phrase: str) -> None:
    assert realtime_hint(phrase) == "get_current_time"


async def test_every_clock_variant_returns_24h_clock_with_tz() -> None:
    reg = build_default_registry(TZ)
    for phrase in _time_variants():
        answer = await deterministic_local_answer(phrase, reg)
        assert answer is not None, phrase
        assert "সময়:" in answer, phrase
        assert f"({TZ})" in answer, phrase
        assert _TIME_RE.search(answer), phrase  # 24-hour HH:MM
        for word in _PERIOD_WORDS:
            assert word not in answer, (phrase, word)  # no time-of-day words


def test_nukta_and_precomposed_forms_are_folded_equal() -> None:
    a = "এখন কয়টা বাজে?"
    pre = a.replace(NUKTA, YYA)
    nuk = pre.replace(YYA, NUKTA)
    assert pre != nuk  # genuinely different codepoints
    assert fold_bengali(pre) == fold_bengali(nuk)
    assert realtime_hint(pre) == realtime_hint(nuk) == "get_current_time"


def test_negative_controls_are_not_time_queries() -> None:
    for phrase in ["গান বাজে", "আমার নাম কী?", "123 * 456 কত?", "ঢাকায় আবহাওয়া কেমন?"]:
        assert realtime_hint(phrase) != "get_current_time", phrase


# Battery from the final review: ordinary, duration, compound, quoted,
# programming and other-city questions must never be answered with the local clock.
@pytest.mark.parametrize(
    "phrase",
    [
        "আজ কত টাকা খরচ হলো?",
        "সময় কম, তাড়াতাড়ি করো",
        "সময় কেমন কাটছে?",
        "টাইম কত লাগে?",
        "What time did the train leave yesterday?",
        '"এখন কয়টা বাজে?" শব্দটির বাংলা অর্থ কী?',
        'Translate "what time is it" into Bengali.',
        'Explain what "what time is it" means.',
        "What is the time complexity of binary search?",
        "O(n) time complexity কী?",
        "datetime.now() কী return করে?",
        "What is the time difference between Dhaka and London?",
    ],
)
def test_battery_non_clock_questions_are_not_intercepted(phrase: str) -> None:
    assert realtime_hint(phrase) != "get_current_time", phrase


# Explicit other-place clock questions: routed to the time class, and answered
# with an honest clarification - never with the default Dhaka clock.
@pytest.mark.parametrize(
    "phrase",
    ["What time is it in Tokyo?", "What is the time in Tokyo?", "লন্ডনে এখন কয়টা বাজে?"],
)
async def test_other_place_clock_question_gets_clarification_not_default_clock(
    phrase: str,
) -> None:
    from apps.bridge import deterministic_local_answer
    from core.tools.registry import build_default_registry

    assert realtime_hint(phrase) == "get_current_time"
    reply = await deterministic_local_answer(phrase, build_default_registry(TZ))
    assert reply is not None
    assert "সময়:" not in reply  # never the Dhaka wall clock
    assert "শুধু ঢাকার সময়" in reply


async def test_dhaka_named_clock_question_still_uses_the_clock() -> None:
    from apps.bridge import deterministic_local_answer
    from core.tools.registry import build_default_registry

    reply = await deterministic_local_answer(
        "what is the time in Dhaka?", build_default_registry(TZ)
    )
    assert reply is not None and f"({TZ})" in reply


# Compound requests: a clock phrase plus another intent must NOT be answered by
# the clock fast path (that would silently drop the other part).
@pytest.mark.parametrize(
    "phrase",
    [
        "123 * 456 কত? এখন কয়টা বাজে?",
        "ঢাকায় আবহাওয়া কেমন? এখন কয়টা বাজে?",
        "আমার নাম জাহিদ, এখন কয়টা বাজে?",
    ],
)
async def test_compound_request_is_not_truncated_by_clock_fast_path(phrase: str) -> None:
    from apps.bridge import deterministic_local_answer
    from core.tools.registry import build_default_registry

    assert await deterministic_local_answer(phrase, build_default_registry(TZ)) is None


def test_memory_plus_clock_is_compound_but_plain_memory_is_not() -> None:
    """The memory shortcut in handlers is gated on this: a memory question with a
    clock phrase must be treated as compound (no name-only truncation), while a
    plain memory question keeps its deterministic shortcut."""
    from apps.bridge import is_compound_request

    assert detect_memory_query("আমার নাম কী? এখন কয়টা বাজে?") == "name"
    assert is_compound_request("আমার নাম কী? এখন কয়টা বাজে?") is True
    assert detect_memory_query("আমার নাম কী?") == "name"
    assert is_compound_request("আমার নাম কী?") is False


@pytest.mark.parametrize(
    "phrase",
    [
        "এখন কত সময় বাজে?",
        "What is the time now?",
        "What is the time in Dhaka?",
        "current time please",
    ],
)
def test_battery_clock_variants_that_were_missed_now_route(phrase: str) -> None:
    assert realtime_hint(phrase) == "get_current_time", phrase


# Independent-QA false positives (2026-12-13): duration/statement sentences that
# the widened clock regex must NOT answer with the wall clock.
@pytest.mark.parametrize(
    "phrase",
    [
        "ঢাকা থেকে চট্টগ্রাম কত সময় লাগে?",
        "রান্না করতে কত সময় লাগে?",
        "এটা কত সময় নেবে?",
        "পরীক্ষার কত সময় বাকি?",
        "গান বাজে কত জোরে",
        "বর্তমান সময়ে দাম বেড়েছে",
        "what is the time difference between Dhaka and London",
        "at the current time, prices are high",
    ],
)
def test_duration_and_statement_sentences_are_not_clock_queries(phrase: str) -> None:
    assert realtime_hint(phrase) != "get_current_time", phrase


# ── Task B: accurate deterministic formatting ───────────────────────────────


@pytest.mark.parametrize(
    ("hour", "minute"),
    [(0, 5), (6, 30), (12, 0), (15, 42), (21, 10)],  # midnight/morning/noon/afternoon/evening
)
def test_format_local_time_is_24h_and_correct(hour: int, minute: int) -> None:
    out = format_local_time(datetime(2026, 12, 13, hour, minute), TZ)
    assert f"সময়: {hour:02d}:{minute:02d} ({TZ})" in out
    assert "রবিবার" in out  # 2026-12-13 is a Sunday
    for word in _PERIOD_WORDS:
        assert word not in out


def test_clock_never_reuses_a_previous_result(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.tools.builtin as builtin

    times = iter([datetime(2026, 12, 13, 10, 0), datetime(2026, 12, 13, 22, 30)])

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            value = next(times)
            return value.replace(tzinfo=tz) if tz else value

    monkeypatch.setattr(builtin, "datetime", _FrozenDT)
    first = asyncio.run(builtin._run_current_time(TZ))
    second = asyncio.run(builtin._run_current_time(TZ))
    assert "সময়: 10:00" in first
    assert "সময়: 22:30" in second  # a different, fresh value - never cached


def test_requested_timezone_label_is_honored() -> None:
    assert "সময়: 23:59 (UTC)" in format_local_time(datetime(2026, 12, 13, 23, 59), "UTC")
    assert "সময়: 23:59 (Asia/Tokyo)" in format_local_time(
        datetime(2026, 12, 13, 23, 59), "Asia/Tokyo"
    )


# ── Task C: integration through the real handler ────────────────────────────


async def _seed_turn(deps: Deps, text: str) -> Message:
    async with deps.session_factory() as session:
        conversation = await session.scalar(select(Conversation).where(Conversation.chat_id == "x"))
        if conversation is None:
            user_id = await session.scalar(select(User.id))
            conversation = Conversation(channel="telegram", chat_id="x", user_id=user_id)
            session.add(conversation)
            await session.flush()
        event_id = uuid.uuid4()
        session.add(
            Event(
                id=event_id,
                channel="telegram",
                channel_message_id=str(uuid.uuid4()),
                payload={"text": text},
            )
        )
        inbound = Message(
            conversation_id=conversation.id,
            direction="in",
            role="user",
            text=text,
            content={"text": text},
            event_id=event_id,
        )
        session.add(inbound)
        await session.commit()
        ref = await session.scalar(select(Message).where(Message.id == inbound.id))
        assert ref is not None
        return ref


async def _chat(deps: Deps, text: str) -> str:
    inbound = await _seed_turn(deps, text)
    unified = SimpleNamespace(type="text", text=text, command=None, chat_id="x")
    return await handlers._chat_reply(deps, inbound, unified)  # type: ignore[arg-type]


async def test_time_query_makes_zero_llm_calls(fake_deps: Deps) -> None:
    await bootstrap_owner(fake_deps)

    async def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("LLM must NOT be called for a deterministic time query")

    fake_deps.llm.complete = _boom  # type: ignore[assignment]
    reply = await _chat(fake_deps, "এখন কয়টা বাজে?")
    assert "সময়:" in reply and f"({TZ})" in reply
    for word in _PERIOD_WORDS:
        assert word not in reply


async def test_rapid_time_then_arithmetic_is_isolated(fake_deps: Deps) -> None:
    await bootstrap_owner(fake_deps)
    first = await _chat(fake_deps, "এখন কয়টা বাজে?")
    second = await _chat(fake_deps, "123 * 456 কত?")
    assert "সময়:" in first and f"({TZ})" in first
    assert second == "[calculator] ফলাফল: 56088"  # no clock leaked from turn 1


async def test_existing_calculator_and_memory_still_work(fake_deps: Deps) -> None:
    await bootstrap_owner(fake_deps)
    assert await _chat(fake_deps, "৯ * ৯ কত?") == "[calculator] ফলাফল: 81"
    await _chat(fake_deps, "My codename is Nilpakhi-729")  # learning turn
    recall = await _chat(fake_deps, "What is my codename?")
    assert "Nilpakhi-729" in recall
