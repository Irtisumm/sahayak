"""Sprint cloud runner: ONE bridge, ONE ledger, phases allocated by the lead.

The shared authorization lives in benchmarks/hermes/sprint_budget.json and is
enforced by the bridge started here. No other process holds a key or a budget,
so no agent can create a competing authorization or race the ledger.

Phases (each = 1 model request, chosen explicitly, no retries/fallback):
  smoke   - synthetic one-liner (provider sanity)
  tool    - real tool call (todo_list) executed by Hermes
  skill   - agent-driven use of the native json-key-hygiene skill
  memory  - answer grounded in the disposable synthetic memory DB
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

from _creds import resolve  # noqa: E402

from core.api_budget import Price, RequestBudget  # noqa: E402
from core.db.models import MemoryFact  # noqa: E402
from core.db.session import create_all  # noqa: E402
from core.memory_readonly import render_context, search  # noqa: E402
from core.model_bridge import BridgeConfig, BridgeServer, make_litellm_completer  # noqa: E402

HERMES = Path(r"C:\Users\ASUS OLED\projects\hermes-dev\hermes-agent\.venv\Scripts\hermes.exe")
LEDGER = WT / "benchmarks" / "hermes" / "sprint_budget_v2.json"
OWNER = uuid.uuid4()


class _Recorder:
    def __init__(self) -> None:
        self.usage: list[dict[str, int]] = []
        self._inner = make_litellm_completer()

    def __call__(
        self, route: Any, messages: list[dict[str, Any]], max_tokens: int, tools: Any
    ) -> dict[str, Any]:
        result = self._inner(route, messages, max_tokens, tools)
        self.usage.append(dict(result.get("usage") or {}))
        return result


def _build_memory_db(path: Path) -> None:
    async def _build() -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    MemoryFact(
                        user_id=OWNER,
                        key="observatory",
                        value="Vela-101",
                        status="active",
                        dedupe_hash="observatory:Vela-101",
                    ),
                    MemoryFact(
                        user_id=OWNER,
                        key="workshop",
                        value="Anvil-303",
                        status="active",
                        dedupe_hash="workshop:Anvil-303",
                    ),
                    MemoryFact(
                        user_id=OWNER,
                        key="forge",
                        value="Ember-9",
                        status="forgotten",
                        dedupe_hash="forge:Ember-9",
                    ),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())


def _run_hermes(
    token: str, prompt: str, toolsets: str, max_turns: int
) -> tuple[int, list[str], str]:
    env = {**os.environ, "SAHAYAK_BRIDGE_TOKEN": token}
    command = [
        str(HERMES),
        "chat",
        "-q",
        prompt,
        "--oneshot",
        "-m",
        "sahayak-qwen37-flash",
        "--provider",
        "sahayak-bridge",
        "--safe-mode",
        "--ignore-rules",
        "-t",
        toolsets,
        "--max-turns",
        str(max_turns),
        "--format",
        "stream-json",
    ]
    tools: list[str] = []
    final = ""
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=240,
            check=False,
        )
        exit_code = completed.returncode
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "tool_use":
                tools.append(str(event.get("name")))
            if event.get("type") == "result":
                final = str(event.get("text") or "")
    except subprocess.TimeoutExpired:
        exit_code = -1
    return exit_code, tools, final


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", required=True, choices=["smoke", "tool", "skill", "memory"])
    args = parser.parse_args()

    key = resolve("TOKEN_HARBOR_API_KEY")
    if not key:
        print("REFUSED: TOKEN_HARBOR_API_KEY absent")
        return 2
    # The bridge process reads provider keys from ITS environment.
    os.environ["TOKEN_HARBOR_API_KEY"] = key

    budget = RequestBudget(
        max_requests=12,
        max_input_tokens=120_000,
        max_output_tokens=8_192,
        max_cost_usd=0.006,
        deadline_seconds=3_600.0,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=LEDGER,
    )
    if budget.expired:
        print(f"STOP: shared authorization expired ({budget.state_path})")
        return 1
    if not LEDGER.exists():
        # Record activation + absolute expiry BEFORE any transmission.
        budget._persist()
        print(f"ledger activated: {LEDGER}")

    recorder = _Recorder()
    token = secrets.token_hex(24)
    token_file = Path(os.environ.get("TEMP", "/tmp")) / "sahayak_bridge_token.txt"
    token_file.write_text(token, encoding="utf-8")
    config = BridgeConfig(token=token, port=8791, max_output_tokens=512, budget=budget)
    server = ThreadingHTTPServer(
        (config.host, config.port), BridgeServer(config, recorder).make_handler()
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.5)

    prompts = {
        "smoke": ("Reply with exactly the token SMOKE-OK and nothing else.", "todo", 1),
        "tool": ("Use the todo_list tool to show the current list, then reply DONE.", "todo", 2),
        "skill": (
            "MANDATORY: your first action MUST be the skills_list tool, and your "
            "second MUST be skill_view on json-key-hygiene. Then normalise this "
            "JSON strictly per that skill's procedure: "
            '{"Order ID": "SO-77", "Customer Name": "Karim", "TOTAL": "199"}. '
            "If you answer without having called those two tools first, the task is "
            "a failure. Reply with only the normalised JSON.",
            "skills",
            4,
        ),
        "memory": ("", "todo", 1),  # filled below after retrieval
    }
    prompt, toolsets, turns = prompts[args.phase]

    memory_db: Path | None = None
    memory_context = ""
    if args.phase == "memory":
        memory_db = Path(WT / "benchmarks" / "hermes" / "sprint_memory.db")
        _build_memory_db(memory_db)
        hits = search(memory_db, "amar observatory er nam ki", str(OWNER))
        memory_context = render_context(hits)
        print(f"retrieved = {[(h.key, h.value) for h in hits]}")
        if not memory_context:
            print("FAIL: no retrieval")
            return 1
        prompt = (
            "Answer in Bengali using ONLY these memory lines. Do not call any tool. "
            f"One short sentence.\n\nMEMORY:\n{memory_context}\n\nQUESTION: amar observatory er nam ki?"
        )

    started = time.perf_counter()
    exit_code, tools, final = _run_hermes(token, prompt, toolsets, turns)
    elapsed = time.perf_counter() - started
    server.shutdown()
    token_file.unlink(missing_ok=True)

    if LEDGER.exists():
        state = json.loads(LEDGER.read_text(encoding="utf-8"))
    else:
        state = {"used_requests": 0, "used_cost": 0.0}
        print("NOTE: ledger absent -> the bridge received zero requests")
    input_total = sum(u.get("prompt_tokens", 0) for u in recorder.usage)
    output_total = sum(u.get("completion_tokens", 0) for u in recorder.usage)
    print(f"phase          = {args.phase}")
    print(f"requests       = {state['used_requests']}/{budget.max_requests}")
    print(f"input_tokens   = {input_total} (this phase) | limit 60000")
    print(f"output_tokens  = {output_total} (this phase) | limit 4096")
    print(f"cost_usd       = {state['used_cost']:.6f} / 0.003")
    print(f"tool_events    = {tools}")
    print(f"final_text     = {final[:220]!r}")
    print(f"hermes_exit    = {exit_code}")
    print(f"elapsed_s      = {elapsed:.1f}")
    if memory_db is not None:
        print(f"grounded_in_db = {'Vela-101' in final}")
    return 0 if exit_code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
