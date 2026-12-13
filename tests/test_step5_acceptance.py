"""Step-5 acceptance criteria, proven deterministically (no live LLM needed).

The memory safety-net makes recall 100% accurate straight from SQLite; the
no-fake contract is verified by raising ``LLMUnavailable`` and asserting the
handler answers from memory instead of echoing ``[fake]``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from apps.worker import handlers
from core.db.models import Outbox, UserPreference
from tests.conftest import SpyingQueue, bootstrap_owner


def _owner_message(text: str, message_id: int) -> dict:
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "from": {"id": 12345, "first_name": "Test"},
            "chat": {"id": 12345, "type": "private"},
            "date": int(datetime.now().timestamp()),
            "text": text,
        },
    }


async def _ingest(deps, text: str, message_id: int) -> None:
    spy = SpyingQueue()
    deps.queue = spy
    await deps.gateway.ingest("telegram", _owner_message(text, message_id))
    await handlers.process_event(deps, event_id=spy.enqueued[0][1]["event_id"])


async def _latest_reply(deps) -> str:
    async with deps.session_factory() as session:
        out = (await session.execute(select(Outbox).order_by(Outbox.id.desc()))).scalars().first()
    return (out.payload or {}).get("text", "") if out else ""


async def _prefs(deps) -> dict[str, str]:
    async with deps.session_factory() as session:
        rows = (await session.execute(select(UserPreference.key, UserPreference.value))).all()
    return {k: v for k, v in rows}


async def test_acceptance_full_memory_cycle(fake_deps) -> None:
    """Tests 1–6: save → recall → update → re-recall, all deterministic."""
    await bootstrap_owner(fake_deps)

    await _ingest(fake_deps, "আমার নাম Jahid", 9001)
    await _ingest(fake_deps, "আমি ঢাকায় থাকি", 9002)

    # Test 1 & 2: saved.
    prefs = await _prefs(fake_deps)
    assert prefs["নাম"] == "Jahid"
    assert prefs["শহর"] == "ঢাকা"

    # Test 3: location recall is deterministic and exact.
    await _ingest(fake_deps, "আমি কোথায় থাকি?", 9003)
    assert "ঢাকা" in await _latest_reply(fake_deps)

    # Test 6: preference update.
    await _ingest(fake_deps, "আমি এখন চট্টগ্রামে থাকি", 9004)
    assert (await _prefs(fake_deps))["শহর"] == "চট্টগ্রাম"
    await _ingest(fake_deps, "আমি কোথায় থাকি?", 9005)
    assert "চট্টগ্রাম" in await _latest_reply(fake_deps)

    # Test 5: persistence across "restart" (fresh Deps over the same DB).

    settings_copy = fake_deps.settings.model_copy()
    from core.deps import Deps

    fresh = Deps(settings_copy)
    fresh.adapters["telegram"] = fake_deps.adapters["telegram"]
    fresh.queue = fake_deps.queue
    await _ingest(fresh, "আমার নাম কী এবং আমি কোথায় থাকি?", 9006)
    reply = await _latest_reply(fresh)
    assert "Jahid" in reply or "জাহিদ" in reply
    assert "চট্টগ্রাম" in reply


async def test_no_fake_when_llm_unavailable(fake_deps, monkeypatch) -> None:
    """The determinative no-``[fake]`` guarantee (acceptance 2 + reliability)."""
    await bootstrap_owner(fake_deps)

    async def _unavailable(alias, messages, **kwargs):
        from core.models.llm_router import LLMUnavailable

        raise LLMUnavailable("simulated outage")

    # Learn a fact first (LLM is up for the save turn — we only fail the recall).
    await _ingest(fake_deps, "আমার নাম Jahid", 9101)

    monkeypatch.setattr(fake_deps.llm, "complete", _unavailable)

    await _ingest(fake_deps, "আমার নাম কী?", 9102)
    reply = await _latest_reply(fake_deps)
    assert "[fake]" not in reply
    assert "Jahid" in reply

    # A non-deterministic question gets the honest notice, never the echo.
    await _ingest(fake_deps, "জীবনের মানে কী?", 9103)
    reply2 = await _latest_reply(fake_deps)
    assert "[fake]" not in reply2
    assert "Ollama" in reply2 or "লোকাল এআই" in reply2
