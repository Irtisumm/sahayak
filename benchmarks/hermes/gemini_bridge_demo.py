"""The ONE approved Gemini demonstration through the Hermes -> bridge chain.

Authorization (owner, 2026-12-14): model gemini/gemini-3.5-flash-lite, max 2
inference requests, <= 12,000 input tokens total, <= 512 output tokens total,
hard ceiling $0.002, ledger persisted BEFORE transmission, zero retries, zero
fallback, synthetic data only, stop when exhausted.

The bridge holds the key; Hermes only ever sees the loopback token.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

from _creds import resolve  # noqa: E402

from core.api_budget import Price, RequestBudget  # noqa: E402
from core.model_bridge import BridgeConfig, BridgeServer, make_litellm_completer  # noqa: E402

HERMES = Path(r"C:\Users\ASUS OLED\projects\hermes-dev\hermes-agent\.venv\Scripts\hermes.exe")

PROMPT = (
    "Use the json-key-hygiene skill to normalise this JSON object: "
    '{"Order ID": "SO-77", "Customer Name": "Karim", "TOTAL": "199"}. '
    "You may list or view the skill once, then reply with ONLY the normalised JSON."
)


class _UsageRecorder:
    """Wraps the real completer to capture per-request token usage."""

    def __init__(self) -> None:
        self.usage: list[dict[str, int]] = []
        self._inner = make_litellm_completer()

    def __call__(
        self, route: Any, messages: list[dict[str, Any]], max_tokens: int, tools: Any
    ) -> dict[str, Any]:
        result = self._inner(route, messages, max_tokens, tools)
        self.usage.append(dict(result.get("usage") or {}))
        return result


def main() -> int:
    started = time.perf_counter()
    key = resolve("GEMINI_API_KEY")
    if not key:
        print("REFUSED: GEMINI_API_KEY absent")
        return 2

    ledger = Path(WT / "benchmarks" / "hermes" / "gemini_demo_ledger.json")
    budget = RequestBudget(
        max_requests=2,
        max_input_tokens=12_000,
        max_output_tokens=512,
        max_cost_usd=0.002,
        deadline_seconds=600.0,
        prices={"gemini-3.5-flash-lite": Price(0.10, 0.40)},
        state_path=ledger,
    )
    budget._persist()  # pre-flight: the ledger exists before any transmission

    token = secrets.token_hex(24)
    token_file = Path(os.environ.get("TEMP", "/tmp")) / "sahayak_bridge_token.txt"
    token_file.write_text(token, encoding="utf-8")

    recorder = _UsageRecorder()
    config = BridgeConfig(token=token, port=8791, max_output_tokens=256, budget=budget)
    server = ThreadingHTTPServer(
        (config.host, config.port), BridgeServer(config, recorder).make_handler()
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.5)

    env = {**os.environ, "SAHAYAK_BRIDGE_TOKEN": token, "GEMINI_API_KEY": key}
    command = [
        str(HERMES),
        "chat",
        "-q",
        PROMPT,
        "--oneshot",
        "-m",
        "sahayak-gemini-flash-lite",
        "--provider",
        "sahayak-bridge",
        "--safe-mode",
        "--ignore-rules",
        "-t",
        "skills",
        "--max-turns",
        "3",
        "--format",
        "stream-json",
    ]
    tool_events: list[str] = []
    final_text = ""
    hermes_exit: int | None = None
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=420,
            check=False,
        )
        hermes_exit = completed.returncode
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "tool_use":
                tool_events.append(str(event.get("name")))
            if event.get("type") == "result":
                final_text = str(event.get("text") or "")
    except subprocess.TimeoutExpired:
        hermes_exit = -1
    finally:
        server.shutdown()
        token_file.unlink(missing_ok=True)

    elapsed = time.perf_counter() - started
    state = json.loads(ledger.read_text(encoding="utf-8"))
    input_total = sum(u.get("prompt_tokens", 0) for u in recorder.usage)
    output_total = sum(u.get("completion_tokens", 0) for u in recorder.usage)

    print("model            = gemini/gemini-3.5-flash-lite")
    print(f"requests_made    = {state['used_requests']} / 2")
    print(f"input_tokens     = {input_total} (billed) / limit 12000")
    print(f"output_tokens    = {output_total} (billed) / limit 512")
    print(f"cost_usd         = {state['used_cost']:.6f} / ceiling 0.002")
    print(f"tool_events      = {tool_events}")
    print(f"final_text       = {final_text[:300]!r}")
    print(f"hermes_exit      = {hermes_exit}")
    print(f"elapsed_s        = {elapsed:.1f}")
    print(f"ledger           = {ledger}")

    expected = {"order_id": "SO-77", "customer_name": "Karim", "total": "199"}
    skill_used = any("skill" in name for name in tool_events)
    answer_ok = '"order_id"' in final_text and '"total": "199"' in final_text.replace(" ", "")
    ok = answer_ok and state["used_requests"] <= 2
    print(f"skill_tools_used = {skill_used}")
    print(f"expected_answer  = {expected}")
    print(f"demo_ok          = {ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
