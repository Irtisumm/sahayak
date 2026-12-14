"""Agent demonstration: real retrieval from a disposable DB, answered by Hermes.

Flow: build a throwaway SQLite memory -> query it read-only (multilingual) ->
inject ONLY the retrieved lines -> the agent answers from that context.

No production memory, no cloud spend (local Ollama via the proven path).

Usage:
    HERMES_EXE=".../.venv/Scripts/hermes.exe" python benchmarks/hermes/memory_agent_demo.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import uuid
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))

from core.db.models import MemoryFact  # noqa: E402
from core.db.session import create_all  # noqa: E402
from core.hermes_adapter import HermesAdapter, HermesUnavailable  # noqa: E402
from core.memory_readonly import render_context, search  # noqa: E402

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
QUERY = "amar observatory er nam ki"


def _fact(owner: uuid.UUID, key: str, value: str, status: str = "active") -> MemoryFact:
    return MemoryFact(
        user_id=owner, key=key, value=value, status=status, dedupe_hash=f"{key}:{value}"
    )


async def build(path: Path) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    await create_all(async_sessionmaker(engine, expire_on_commit=False))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                _fact(OWNER, "observatory", "Vela-101"),
                _fact(OWNER, "workshop", "Anvil-303"),
                _fact(OWNER, "forge", "Ember-9", "forgotten"),
                _fact(OTHER, "observatory", "Coral-999"),
            ]
        )
        await session.commit()
    await engine.dispose()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sahayak_mem_")) / "memory.db"
    asyncio.run(build(tmp))
    print(f"synthetic_db = {tmp}")

    adapter = HermesAdapter(toolsets=("todo",), max_turns=1, timeout_seconds=300)
    facts = search(tmp, QUERY, str(OWNER))
    print(f"query        = {QUERY!r}")
    print(f"retrieved    = {[(f.key, f.value) for f in facts]}")
    if not facts:
        print("FAIL: no retrieval")
        return 1
    context = render_context(facts)
    print(f"context      = {context!r}")

    prompt = (
        "Answer in Bengali using ONLY these memory lines. Do not call any tool. "
        f"One short sentence.\n\nMEMORY:\n{context}\n\nQUESTION: {QUERY}"
    )
    started = time.perf_counter()
    try:
        reply = adapter.ask(prompt)
    except HermesUnavailable as exc:
        print(f"FAIL: {exc}")
        return 1
    elapsed = time.perf_counter() - started

    print(f"agent_answer = {reply.text!r}")
    print(f"wall_s       = {elapsed:.1f}")
    print(f"tools_used   = {reply.tools_used}")
    ok = "Vela-101" in reply.text
    print(f"answer_grounded_in_db = {ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
