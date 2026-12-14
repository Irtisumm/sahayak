"""Ask the model to enumerate the tools it actually has, per toolset.

Behavioural evidence of schema enforcement: the model can only name tools that
Hermes put in its request schema. Run it under two allow-lists and compare.

    python benchmarks/hermes/tool_schema_check.py --toolsets todo
    python benchmarks/hermes/tool_schema_check.py --toolsets file

Expected: ``todo`` -> only todo_list; ``file`` -> read_file/write_file/patch/
search_files, and never ``terminal`` or a browser tool.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))

from core.hermes_adapter import HermesAdapter, HermesUnavailable  # noqa: E402

PROMPT = (
    "List every tool name that is currently available to you. Reply with a comma "
    "separated list only. Do not call any tool."
)

ALWAYS_FORBIDDEN = {"terminal", "process_manage", "browser_navigate", "computer_use"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--toolsets", default="todo")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()

    toolsets = tuple(part.strip() for part in args.toolsets.split(",") if part.strip())
    print(f"allow_list = {toolsets}")

    adapter = HermesAdapter(toolsets=toolsets, max_turns=1, timeout_seconds=args.timeout)
    started = time.perf_counter()
    try:
        reply = adapter.ask(PROMPT)
    except HermesUnavailable as exc:
        print(f"NO_RESPONSE after {time.perf_counter() - started:.1f}s: {exc}")
        return 1

    print(f"wall_s     = {time.perf_counter() - started:.1f}")
    print(f"text       = {reply.text!r}")
    print(f"tools_used = {reply.tools_used}")

    lowered = reply.text.lower()
    leaked = sorted(name for name in ALWAYS_FORBIDDEN if name in lowered)
    print(f"forbidden_tools_reported = {leaked}")
    print(f"schema_ok = {not leaked}")
    return 0 if not leaked else 1


if __name__ == "__main__":
    raise SystemExit(main())
