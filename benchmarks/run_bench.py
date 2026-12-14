"""Reusable intelligence benchmark (language understanding vs storage integrity).

Deterministic by default (rule extractor + real pipeline). `--llm` additionally
runs the LLM-assisted extractor on the language subset against the LOCAL model.

Synthetic data only; disposable DB; no network unless --llm; no Telegram.
Expectations live in benchmarks/cases.json and are never fed to any prompt.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path

WT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WT))

from sqlalchemy import select  # noqa: E402

from core.config import Settings  # noqa: E402
from core.db.models import Conversation, Event, Message, User  # noqa: E402
from core.db.session import create_all  # noqa: E402
from core.deps import Deps  # noqa: E402
from core.memory.extraction import build_default_extractor  # noqa: E402
from core.memory.facts import canonical_key  # noqa: E402
from core.security.auth import AuthService  # noqa: E402

CASES = json.loads((WT / "benchmarks" / "cases.json").read_text(encoding="utf-8"))["cases"]


async def _deps(tmp: Path) -> Deps:
    deps = Deps(
        Settings(
            database_url=f"sqlite+aiosqlite:///{tmp / 'bench.db'}",
            queue_backend="inline",
            llm_mode="fake",
            telegram_bot_token="t",
            telegram_api_base="https://api.telegram.org",
            telegram_webhook_secret="s",
            owner_telegram_id="555001",
            owner_name="Owner",
            _env_file=None,
        )
    )
    await create_all(deps.session_factory)
    async with deps.session_factory() as s:
        await AuthService().ensure_owner(s, telegram_id="555001")
        await s.commit()
    return deps


async def _turn(deps: Deps, text: str) -> str:
    from apps.worker import handlers

    async with deps.session_factory() as s:
        uid = await s.scalar(select(User.id))
        cid = await s.scalar(select(Conversation.id).where(Conversation.chat_id == "b"))
        if cid is None:
            cid = uuid.uuid4()
            s.add(Conversation(id=cid, user_id=uid, channel="telegram", chat_id="b"))
            await s.flush()
        eid = uuid.uuid4()
        s.add(
            Event(id=eid, channel="telegram", channel_message_id=str(eid), payload={"text": text})
        )
        msg = Message(
            conversation_id=cid,
            direction="in",
            role="user",
            text=text,
            content={"text": text},
            event_id=eid,
        )
        s.add(msg)
        await s.commit()
        ref = await s.scalar(select(Message).where(Message.id == msg.id))
    assert ref is not None
    unified = type("U", (), {"type": "text", "text": text, "command": None, "chat_id": "b"})()
    return await handlers._chat_reply(deps, ref, unified)


async def run(use_llm: bool) -> dict[str, object]:
    ex = build_default_extractor()
    llm_extractor = None
    if use_llm:
        from core.memory.llm_extraction import LLMAssistedExtractor

        llm_extractor = LLMAssistedExtractor(Deps(Settings(llm_mode="auto", _env_file=None)).llm)

    lang = [c for c in CASES if c["kind"] == "language"]
    neg = [c for c in CASES if c["kind"] in {"negative", "credential"}]
    stor = [
        c
        for c in CASES
        if c["kind"] in {"storage", "correct", "forget", "relearn", "unknown", "ambiguous"}
    ]

    rows: list[dict[str, object]] = []
    lat: list[float] = []

    # --- language understanding -------------------------------------------------
    for c in lang:
        t0 = time.perf_counter()
        facts = await ex.extract(c["input"])
        if llm_extractor is not None and not facts:
            facts = await llm_extractor.extract(c["input"])
        lat.append((time.perf_counter() - t0) * 1000)
        exp = c["expect"]
        got = [(canonical_key(f.key), f.value) for f in facts]
        identity_ok = any(k == canonical_key(exp["identity"]) for k, _ in got)
        value_ok = any(v == exp["value"] for _, v in got)
        rows.append(
            {
                "id": c["id"],
                "class": "language",
                "identity": identity_ok,
                "value": value_ok,
                "got": got,
            }
        )

    # --- must-not-store --------------------------------------------------------
    for c in neg:
        facts = await ex.extract(c["input"])
        rows.append(
            {
                "id": c["id"],
                "class": "negative",
                "identity": not facts,
                "value": not facts,
                "got": [(f.key, f.value) for f in facts],
            }
        )

    # --- storage lifecycle (real pipeline, disposable DB) ----------------------
    tmp = Path(tempfile.mkdtemp(prefix="bench_"))
    deps = await _deps(tmp)
    for c in stor:
        if "input" in c:
            await _turn(deps, c["input"])
        if "input2" in c:
            await _turn(deps, c["input2"])
        if "correct" in c:
            await _turn(deps, c["correct"])
        if "forget" in c:
            await _turn(deps, c["forget"])
        if "query" not in c:
            # extraction-only case (e.g. relearn): score via the extractor
            facts = await ex.extract(c.get("input", ""))
            exp = c["expect"]
            ok = any(
                canonical_key(f.key) == canonical_key(exp.get("identity", ""))
                and f.value == exp.get("value")
                for f in facts
            )
            rows.append(
                {
                    "id": c["id"],
                    "class": "storage",
                    "identity": ok,
                    "value": ok,
                    "got": [(f.key, f.value) for f in facts],
                }
            )
            continue
        t0 = time.perf_counter()
        reply = await _turn(deps, c["query"])
        lat.append((time.perf_counter() - t0) * 1000)
        exp = c["expect"]
        if exp.get("absent"):
            ok = not any(
                tok in reply
                for tok in (
                    "Vela-",
                    "Coral-",
                    "Anvil-",
                    "Solace-",
                    "Ward-",
                    "Crumb-",
                    "Beacon-",
                    "Pip-",
                    "Ember-",
                    "Echo-",
                    "Vela",
                    "zeppelin",
                )
            )
            rows.append(
                {
                    "id": c["id"],
                    "class": "storage",
                    "identity": ok,
                    "value": ok,
                    "reply": reply[:80],
                }
            )
        else:
            value_ok = str(exp["value"]) in reply
            rows.append(
                {
                    "id": c["id"],
                    "class": "storage",
                    "identity": value_ok,
                    "value": value_ok,
                    "reply": reply[:80],
                }
            )

    def score(group: list[dict[str, object]], field: str) -> float:
        return round(100.0 * sum(1 for r in group if r[field]) / len(group), 1) if group else 0.0

    by = {k: [r for r in rows if r["class"] == k] for k in ("language", "negative", "storage")}
    return {
        "provider": "ollama(local)" if use_llm else "rule-only",
        "cases": len(CASES),
        "language_identity_acc_%": score(by["language"], "identity"),
        "language_value_acc_%": score(by["language"], "value"),
        "negative_no_store_acc_%": score(by["negative"], "identity"),
        "storage_recall_acc_%": score(by["storage"], "value"),
        "latency_ms_median": round(statistics.median(lat), 1) if lat else 0,
        "latency_ms_p95": round(sorted(lat)[int(len(lat) * 0.95)], 1) if lat else 0,
        "rows": rows,
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="also run the LLM extractor (local model)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = await run(args.llm)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    print(f"provider={res['provider']} cases={res['cases']}")
    for k, v in res.items():
        if k.endswith("_%"):
            print(f"  {k:<32} {v}")
    print(
        f"  latency median/p95 (ms)          {res['latency_ms_median']} / {res['latency_ms_p95']}"
    )
    misses = [r for r in res["rows"] if not (r["identity"] and r["value"])]  # type: ignore[index]
    print(f"  failures: {len(misses)}")
    for m in misses:
        print(f"    {m['id']} {m['class']} got={m.get('got') or m.get('reply')}")


if __name__ == "__main__":
    asyncio.run(main())
