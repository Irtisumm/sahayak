"""Hermes -> Sahayak Model Bridge round trip against a MOCK provider.

No model and no external API is contacted. The bridge answers from a scripted
completer: first turn returns a structured tool_call (todo_list), the second
returns plain text. This proves:

  * Hermes discovers the provider plugin and speaks OpenAI-compatible JSON;
  * a structured tool call survives the bridge unchanged and Hermes executes it;
  * the bridge's request budget bounds the whole loop.

Usage:
    python benchmarks/hermes/bridge_mock_roundtrip.py
Exit 0 when a tool_use event appears in the stream-json output.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))

from core.api_budget import Price, RequestBudget  # noqa: E402
from core.model_bridge import BridgeConfig, BridgeServer  # noqa: E402

HERMES = Path(r"C:\Users\ASUS OLED\projects\hermes-dev\hermes-agent\.venv\Scripts\hermes.exe")
TOKEN = "mock-roundtrip-token"


class _Scripted:
    """Turn 1: a tool call. Turn 2+: a final answer."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(
        self, route: Any, messages: list[dict[str, Any]], max_tokens: int, tools: Any
    ) -> dict[str, Any]:
        self.calls += 1
        if self.calls == 1:
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_mock_1",
                            "type": "function",
                            "function": {"name": "todo_list", "arguments": "{}"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
            }
        return {
            "message": {"role": "assistant", "content": "BRIDGE-ROUNDTRIP-OK"},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 60, "completion_tokens": 8, "total_tokens": 68},
        }


def main() -> int:
    scripted = _Scripted()
    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=50_000,
        max_output_tokens=50_000,
        max_cost_usd=0.01,
        deadline_seconds=120.0,
        prices={"qwen3:4b": Price(0.0, 0.0)},
    )
    config = BridgeConfig(token=TOKEN, port=8791, max_output_tokens=64, budget=budget)
    server_obj = BridgeServer(config, scripted)
    server = __import__("http.server", fromlist=["ThreadingHTTPServer"]).ThreadingHTTPServer(
        (config.host, config.port), server_obj.make_handler()
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.5)
    print(f"mock bridge listening on 127.0.0.1:{config.port}")

    env = {**os.environ, "SAHAYAK_BRIDGE_TOKEN": TOKEN}
    command = [
        str(HERMES),
        "chat",
        "-q",
        "List the todo items, then confirm.",
        "--oneshot",
        "-m",
        "sahayak-qwen3-4b",
        "--provider",
        "sahayak-bridge",
        "--ignore-rules",
        "-t",
        "todo",
        "--max-turns",
        "3",
        "--format",
        "stream-json",
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=180,
            check=False,
        )
    finally:
        server.shutdown()

    tool_names: list[str] = []
    final_text = ""
    for line in completed.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "tool_use":
            tool_names.append(str(event.get("name")))
        if event.get("type") == "result":
            final_text = str(event.get("text") or "")

    print(f"bridge_requests = {scripted.calls}")
    print(f"budget_used     = {budget.used_requests}/{budget.max_requests}")
    print(f"tool_events     = {tool_names}")
    print(f"final_text      = {final_text[:160]!r}")
    print(f"hermes_exit     = {completed.returncode}")

    ok = "todo_list" in tool_names and scripted.calls >= 2 and budget.used_requests <= 3
    print(f"tool_roundtrip_ok = {ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
