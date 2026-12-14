"""End-to-end lifecycle demo: simulated Telegram update -> durable reply.

This driver proves the EXISTING pipeline works end to end on a DISPOSABLE
database, with SIMULATED Telegram updates — no bot, no network, no production
restart:

    gateway.ingest (parse -> owner auth -> idempotent event journal)
      -> InlineQueue("process_event")
        -> handlers.process_event (lease claim, unified message, reply)
          -> handlers._chat_reply (deterministic learn/recall/tools, LLM, D3 gate)
          -> atomic finalization: outbox row + event processed
        -> InlineQueue("dispatch_outbox") -> adapter.send (captured in-process)

Usage (from the repo root):

    uv run python -m apps.integration_demo
    uv run python -m apps.integration_demo --keep-db      # keep the sqlite file
    uv run python -m apps.integration_demo --with-hermes  # ONE local bridge call

``--with-hermes`` is OFF by default: it makes exactly one request to the local
Sahayak Model Bridge (``benchmarks/hermes/bridge_serve.py``) if that bridge is
already running, and refuses before sending when its budget ledger has expired.
No inference happens on the default path (``llm_mode="fake"``).

The same harness is imported by ``tests/test_integration_lifecycle.py`` so the
demo and its regression gates exercise identical code.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.worker import handlers
from core.channels.telegram import TelegramAdapter
from core.config import Settings
from core.db.models import (
    AuditLog,
    Conversation,
    Event,
    MemoryFact,
    Message,
    Outbox,
    User,
    UserPreference,
)
from core.db.session import create_all
from core.deps import Deps
from core.models.llm_router import LLMClient, LLMResult
from core.queue import InlineQueue
from core.security.auth import AuthService

REPO_ROOT = Path(__file__).resolve().parents[1]

OWNER_TELEGRAM_ID = "555001"
OWNER_NAME = "Demo Owner"
STRANGER_TELEGRAM_ID = "999999"

#: A storage acknowledgement — the exact claim class the D3 gate audits. The
#: stock ``FakeLLM`` never emits one (it only echoes), so the gate is exercised
#: with :class:`ScriptedLLM`, a deterministic in-process stand-in model.
STORAGE_ACK = "ঠিক আছে, মনে রাখলাম।"

#: Memory the demo teaches and must still recall after a simulated restart.
OBSERVATORY_VALUE = "Vela-101"


@dataclass(slots=True)
class _TelegramCapture:
    """In-process Telegram transport: records ``sendMessage``, never networks."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    transport: httpx.MockTransport = field(init=False)

    def __post_init__(self) -> None:
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rstrip("/").split("/")[-1]
        body = json.loads(request.content) if request.content else {}
        if method == "sendMessage":
            self.sent.append(body)
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": 900 + len(self.sent)}}
            )
        # getMe / sendChatAction / editMessageText / anything else: ack, no-op.
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 0}})


class _DrainQueue(InlineQueue):
    """``InlineQueue`` that can be awaited, so a simulated turn is synchronous.

    Production (LITE MODE) relies on the dispatcher loop; here the demo needs a
    deterministic boundary, so it drains every spawned job (including the
    ``dispatch_outbox`` job that ``process_event`` enqueues when it finishes).
    """

    async def drain(self, *, max_rounds: int = 50) -> None:
        for _ in range(max_rounds):
            pending = list(self._tasks)
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)


class ScriptedLLM(LLMClient):
    """Deterministic model stub that returns a fixed reply (D3 gate probe).

    Only used to make a MODEL-GENERATED storage acknowledgement observable: the
    test-only ``FakeLLM`` echoes the input and never claims storage. It makes no
    network call and keeps the same interface (``LLMClient.complete``).
    """

    def __init__(self, settings: Settings, text: str) -> None:
        super().__init__(settings)
        self._text = text

    async def complete(
        self,
        alias: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 800,
        mode_override: str | None = None,
    ) -> LLMResult:
        return LLMResult(
            text=self._text, model="scripted", input_tokens=1, output_tokens=1, latency_ms=0
        )


@dataclass(slots=True)
class Turn:
    """One simulated inbound Telegram update and everything it produced."""

    message_id: int
    text: str
    sender_id: str
    replies: list[str]
    event_id: str | None


class LifecycleHarness:
    """Builds a disposable ``Deps`` and drives real updates through the gateway."""

    def __init__(
        self,
        db_path: Path,
        *,
        owner_telegram_id: str = OWNER_TELEGRAM_ID,
        owner_name: str = OWNER_NAME,
    ) -> None:
        self.db_path = Path(db_path)
        self.owner_telegram_id = owner_telegram_id
        self.owner_name = owner_name
        self.capture = _TelegramCapture()
        self.settings = Settings(
            database_url=f"sqlite+aiosqlite:///{self.db_path}",
            queue_backend="inline",
            llm_mode="fake",
            telegram_bot_token="demo-token",
            telegram_api_base="https://api.telegram.org",
            telegram_webhook_secret="demo-secret",
            owner_telegram_id=owner_telegram_id,
            owner_name=owner_name,
            _env_file=None,
        )
        self._deps: Deps | None = None
        self._next_message_id = 100

    # ── lifecycle ──────────────────────────────────────────────────────────
    @property
    def next_message_id(self) -> int:
        """The id the next :meth:`send` will use (for duplicate-delivery probes)."""
        return self._next_message_id + 1

    @property
    def deps(self) -> Deps:
        if self._deps is None:
            raise RuntimeError("harness not started")
        return self._deps

    async def start(self, *, reset_schema: bool = True) -> None:
        deps = Deps(self.settings)
        deps.adapters["telegram"] = TelegramAdapter(
            "demo-token",
            "https://api.telegram.org",
            transport=self.capture.transport,
            webhook_secret="demo-secret",
        )
        deps.queue = _DrainQueue(
            {
                "process_event": partial(handlers.process_event, deps),
                "dispatch_outbox": partial(handlers.dispatch_outbox, deps),
            }
        )
        self._deps = deps
        if reset_schema:
            await create_all(deps.session_factory)
        async with deps.session_factory() as session:
            await AuthService().ensure_owner(
                session, telegram_id=self.owner_telegram_id, display_name=self.owner_name
            )
            # Telegram message ids are monotonic per chat, and the inbox dedupes on
            # (channel, channel_message_id). A simulated "restart" must therefore
            # resume ABOVE the highest journalled id, or fresh updates would be
            # silently discarded as duplicates.
            self._next_message_id = max(self._next_message_id, await self._high_water_mark(session))
            await session.commit()

    async def _high_water_mark(self, session: AsyncSession) -> int:
        values = (await session.execute(select(Event.channel_message_id))).scalars().all()
        numbers = [int(value) for value in values if value and str(value).isdigit()]
        return max(numbers, default=self._next_message_id)

    async def close(self) -> None:
        if self._deps is None:
            return
        await self._deps.queue.close()
        for adapter in self._deps.adapters.values():
            close = getattr(adapter, "aclose", None)
            if close is not None:
                await close()
        bind = self._deps.session_factory.kw.get("bind")
        if bind is not None:
            await bind.dispose()
        self._deps = None

    # ── simulated Telegram intake ──────────────────────────────────────────
    def _payload(self, message_id: int, text: str, sender_id: str) -> dict[str, Any]:
        return {
            "update_id": message_id,
            "message": {
                "message_id": message_id,
                "from": {"id": int(sender_id), "first_name": "Simulated"},
                "chat": {"id": int(sender_id), "type": "private"},
                "date": 1_700_000_000,
                "text": text,
            },
        }

    async def send(
        self,
        text: str,
        *,
        message_id: int | None = None,
        sender_id: str | None = None,
    ) -> Turn:
        """Deliver ONE simulated update and wait for the whole turn to settle."""
        deps = self.deps
        if message_id is None:
            self._next_message_id += 1
            message_id = self._next_message_id
        sender = sender_id or self.owner_telegram_id

        before = len(self.capture.sent)
        await deps.gateway.ingest("telegram", self._payload(message_id, text, sender))
        await self.drain()
        replies = [str(item.get("text", "")) for item in self.capture.sent[before:]]

        return Turn(
            message_id=message_id,
            text=text,
            sender_id=sender,
            replies=replies,
            event_id=await self.event_id_for(message_id),
        )

    async def drain(self) -> None:
        queue = self.deps.queue
        if isinstance(queue, _DrainQueue):
            await queue.drain()

    async def event_id_for(self, message_id: int) -> str | None:
        """Event row for a Telegram ``message_id`` (None when refused/duplicate)."""
        async with self.deps.session_factory() as session:
            event_id = await session.scalar(
                select(Event.id).where(Event.channel_message_id == str(message_id))
            )
        return None if event_id is None else str(event_id)

    async def event_count_for(self, message_id: int) -> int:
        async with self.deps.session_factory() as session:
            return await _count(
                session,
                Event,
                Event.channel == "telegram",
                Event.channel_message_id == str(message_id),
            )

    # ── read-back helpers (what the D3 gate reads) ─────────────────────────
    async def active_facts(self) -> dict[str, str]:
        async with self.deps.session_factory() as session:
            user_id = await session.scalar(select(User.id))
            rows = (
                await session.execute(
                    select(MemoryFact.key, MemoryFact.value).where(
                        MemoryFact.user_id == user_id, MemoryFact.status == "active"
                    )
                )
            ).all()
        return {str(key): str(value) for key, value in rows}

    async def preferences(self) -> dict[str, str]:
        async with self.deps.session_factory() as session:
            user_id = await session.scalar(select(User.id))
            rows = (
                await session.execute(
                    select(UserPreference.key, UserPreference.value).where(
                        UserPreference.user_id == user_id
                    )
                )
            ).all()
        return {str(key): str(value) for key, value in rows}

    async def counts(self) -> dict[str, int]:
        async with self.deps.session_factory() as session:
            return {
                "users": await _count(session, User),
                "conversations": await _count(session, Conversation),
                "events": await _count(session, Event),
                "messages_in": await _count(session, Message, Message.direction == "in"),
                "messages_out": await _count(session, Message, Message.direction == "out"),
                "outbox_sent": await _count(session, Outbox, Outbox.status == "sent"),
                "outbox_pending": await _count(session, Outbox, Outbox.status == "pending"),
                "auth_rejected": await _count(session, AuditLog),
            }

    async def stored_values(self) -> dict[str, set[str]]:
        """Values present in each store (a read-back, not an in-memory claim)."""
        return {
            "memory_facts": set((await self.active_facts()).values()),
            "user_prefs": set((await self.preferences()).values()),
        }


async def _count(session: AsyncSession, model: Any, *where: Any) -> int:
    statement = select(func.count()).select_from(model)
    for condition in where:
        statement = statement.where(condition)
    return int(await session.scalar(statement) or 0)


# ── stages ─────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        suffix = f" — {detail}" if detail else ""
        print(f"  {'PASS' if ok else 'FAIL'}: {name}{suffix}")
        return ok

    def note(self, name: str, detail: str) -> None:
        """Record an OPTIONAL probe (never a lifecycle gate)."""
        self.notes.append(f"{name}: {detail}")
        print(f"  INFO: {name} — {detail}")

    @property
    def failed(self) -> list[str]:
        return [name for name, ok, _ in self.results if not ok]


def _show(turn: Turn) -> str:
    print(f"  user: {turn.text}")
    if not turn.replies:
        print("  bot : <no reply (refused)>")
        return ""
    reply = turn.replies[-1]
    print(f"  bot : {reply}")
    return reply


async def _stage_calculator(harness: LifecycleHarness, report: Report) -> None:
    print("\n[1/6] Deterministic calculator turn (no inference)")
    turn = await harness.send("What is 6*7?")
    reply = _show(turn)
    counts = await harness.counts()
    report.check("calculator answered 42", "42" in reply, repr(reply))
    report.check("turn reached the durable outbox", counts["outbox_sent"] >= 1, f"{counts}")


async def _stage_teach(harness: LifecycleHarness, report: Report) -> None:
    print("\n[2/6] Teach turn: durable storage in BOTH stores")
    turn = await harness.send(f"My observatory is {OBSERVATORY_VALUE}")
    reply = _show(turn)
    values = await harness.stored_values()
    facts, prefs = await harness.active_facts(), await harness.preferences()
    print(f"  stored: memory_facts={facts} user_prefs={prefs}")
    report.check(
        "fact committed to the structured store",
        OBSERVATORY_VALUE in values["memory_facts"],
        f"facts={facts}",
    )
    report.check(
        "fact mirrored into the legacy profile",
        OBSERVATORY_VALUE in values["user_prefs"],
        f"prefs={prefs}",
    )
    # Honest reporting: the deterministic fake model only echoes, so no storage
    # acknowledgement is present and the D3 gate has nothing to audit here.
    report.check(
        "reply contains no unbacked storage claim",
        not handlers._STORAGE_ACK_RE.search(reply),
        "FakeLLM echoes; the ack gate is inert on this path",
    )


async def _stage_ack_gate(harness: LifecycleHarness, report: Report) -> None:
    print("\n[2b] D3 ack gate — acknowledgement WITH a durable commit")
    deps = harness.deps
    original = deps.llm
    deps.llm = ScriptedLLM(deps.settings, STORAGE_ACK)
    try:
        turn = await harness.send("My telescope is Anvil-77")
    finally:
        deps.llm = original
    reply = _show(turn)
    facts = await harness.active_facts()
    print(f"  stored: memory_facts={facts}")
    report.check(
        "acknowledgement preserved after read-back verification",
        reply == STORAGE_ACK,
        f"read-back facts={facts}",
    )

    print("\n[2c] D3 ack gate — acknowledgement WITHOUT any commit")
    deps = harness.deps
    deps.llm = ScriptedLLM(deps.settings, STORAGE_ACK)
    try:
        turn = await harness.send(f"My observatory is not {OBSERVATORY_VALUE}")
    finally:
        deps.llm = original
    reply = _show(turn)
    report.check(
        "unbacked acknowledgement replaced with the honest notice",
        reply == handlers._MEMORY_NOT_STORED_NOTICE,
        repr(reply),
    )


async def _stage_restart(
    harness: LifecycleHarness, report: Report, *, reset_schema: bool
) -> LifecycleHarness:
    print("\n[3/6] Restart simulation: NEW Deps on the SAME sqlite file")
    db_path = harness.db_path
    await harness.close()
    fresh = LifecycleHarness(db_path)
    await fresh.start(reset_schema=reset_schema)
    turn = await fresh.send("What is my observatory?")
    reply = _show(turn)
    report.check(
        "learned value recalled after restart",
        OBSERVATORY_VALUE in reply,
        repr(reply),
    )
    return fresh


async def _stage_isolation(harness: LifecycleHarness, report: Report) -> None:
    print("\n[4/6] Owner isolation: an unknown Telegram user")
    before = await harness.counts()
    turn = await harness.send("hello, who are you?", sender_id=STRANGER_TELEGRAM_ID)
    after = await harness.counts()
    print(f"  before={before}\n  after ={after}")
    report.check("no reply was sent", not turn.replies)
    report.check("no event/journal row was created", after["events"] == before["events"])
    report.check("no outbound message was stored", after["messages_out"] == before["messages_out"])
    report.check(
        "refusal was audited (auth.rejected)",
        after["auth_rejected"] == before["auth_rejected"] + 1,
        f"audit rows {before['auth_rejected']} -> {after['auth_rejected']}",
    )


async def _stage_idempotency(harness: LifecycleHarness, report: Report) -> None:
    print("\n[5/6] Idempotency: duplicate update and replayed event")
    duplicate_of = harness.next_message_id
    first = await harness.send("What is 9*9?", message_id=duplicate_of)
    second = await harness.send("What is 9*9?", message_id=duplicate_of)
    event_rows = await harness.event_count_for(duplicate_of)
    print(f"  replies: first={first.replies} second={second.replies}")
    report.check(
        "duplicate update produced exactly one reply",
        len(first.replies) == 1 and not second.replies,
        f"reply={first.replies}",
    )
    report.check(
        "duplicate update produced exactly one event row",
        event_rows == 1,
        f"event rows for message_id={duplicate_of}: {event_rows}",
    )

    assert first.event_id is not None
    before = len(harness.capture.sent)
    await handlers.process_event(harness.deps, first.event_id)
    await harness.drain()
    replay_replies = len(harness.capture.sent) - before
    report.check(
        "replaying a processed event produced no second reply",
        replay_replies == 0,
        f"new sends={replay_replies}",
    )


async def _stage_hermes(report: Report) -> None:
    print("\n[6/6] Optional Hermes bridge call (--with-hermes)")
    ok, detail = await _call_hermes_once()
    # A refusal/skip is the honest outcome when the ledger is expired or the
    # bridge is not running; it is reported but never counted as a failure of
    # the lifecycle, which is fully offline.
    report.note("hermes bridge probe", f"{'replied' if ok else 'refused/skipped'} — {detail}")


def _ledger_state() -> tuple[Path, dict[str, Any] | None]:
    ledger = REPO_ROOT / "benchmarks" / "hermes" / "sprint_budget_v2.json"
    if not ledger.exists():
        return ledger, None
    try:
        return ledger, json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ledger, None


async def _call_hermes_once() -> tuple[bool, str]:
    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    ledger, state = _ledger_state()
    if state is not None:
        expires = float(state.get("expires_epoch") or 0)
        used = int(state.get("used_requests") or 0)
        if expires and time.time() > expires:
            return (
                False,
                f"REFUSED before sending: authorization ledger {ledger.name} expired "
                f"(used {used} requests). A new owner authorization replaces the ledger.",
            )
    if not token:
        return (
            False,
            "SKIPPED: SAHAYAK_BRIDGE_TOKEN is not set. Start "
            "benchmarks/hermes/bridge_serve.py and export the token to try this.",
        )
    body = {
        "model": "sahayak-qwen37-flash",
        "messages": [
            {"role": "user", "content": "Reply with one short sentence: what is Sahayak?"}
        ],
        "max_tokens": 64,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                "http://127.0.0.1:8791/v1/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        return (
            False,
            f"SKIPPED: local bridge not reachable at 127.0.0.1:8791 ({type(exc).__name__}).",
        )
    if response.status_code != 200:
        return (False, f"REFUSED: bridge returned {response.status_code}: {response.text[:160]}")
    payload = response.json()
    choices = payload.get("choices") or []
    message = (choices[0].get("message") if choices else {}) or {}
    return (True, f"bridge reply: {str(message.get('content') or '').strip()[:200]}")


async def run(*, keep_db: bool, with_hermes: bool) -> int:
    workdir = Path(tempfile.mkdtemp(prefix="sahayak_lifecycle_"))
    db_path = workdir / "demo.db"
    report = Report()

    print("Sahayak integration lifecycle demo")
    print(f"  database : {db_path} (disposable)")
    print("  runtime  : queue=inline, llm_mode=fake (no inference)")
    print("  telegram : simulated updates via gateway.ingest (no bot, no network)")

    harness = LifecycleHarness(db_path)
    await harness.start()
    final: dict[str, int] = {}
    try:
        await _stage_calculator(harness, report)
        await _stage_teach(harness, report)
        await _stage_ack_gate(harness, report)
        harness = await _stage_restart(harness, report, reset_schema=False)
        await _stage_isolation(harness, report)
        await _stage_idempotency(harness, report)
        if with_hermes:
            await _stage_hermes(report)
        final = await harness.counts()
    finally:
        await harness.close()

    print("\nDurable state at the end:")
    for key, value in final.items():
        print(f"  {key:<16} {value}")
    if report.notes:
        print("\nOptional probes (not lifecycle gates):")
        for note in report.notes:
            print(f"  {note}")

    failures = report.failed
    print(f"\nResult: {len(report.results) - len(failures)}/{len(report.results)} checks passed")
    if failures:
        print("Failed: " + ", ".join(failures))
    if keep_db:
        print(f"Kept database: {db_path}")
    return 0 if not failures else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-db", action="store_true", help="keep the disposable sqlite file")
    parser.add_argument(
        "--with-hermes",
        action="store_true",
        help="make ONE call to the local Hermes bridge (off by default)",
    )
    args = parser.parse_args()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    return asyncio.run(run(keep_db=args.keep_db, with_hermes=args.with_hermes))


if __name__ == "__main__":
    raise SystemExit(main())
