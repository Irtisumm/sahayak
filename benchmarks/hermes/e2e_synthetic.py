"""End-to-end synthetic demo: Sahayak read-only memory -> Hermes -> answer.

Runs the smallest possible round trip and prints machine-checkable evidence:

  1. read-only synthetic memory search (no DB, no production data);
  2. one Hermes turn through :class:`core.hermes_adapter.HermesAdapter`
     (safe-mode, toolset ``todo`` only, bounded turns);
  3. the credential gate, which must refuse a secret-shaped prompt locally.

The provider is selectable so the SAME synthetic case can be replayed against a
cloud model and compared with the recorded local baseline (qwen3:4b, 340.7 s).

Usage:
    HERMES_EXE=".../.venv/Scripts/hermes.exe" python benchmarks/hermes/e2e_synthetic.py
    python benchmarks/hermes/e2e_synthetic.py --provider openai
    python benchmarks/hermes/e2e_synthetic.py --provider gemini --model gemini-3.5-flash-lite

Cloud keys are read from the env or benchmarks/cloud/.env.bench and are never
printed — only a redacted fingerprint.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

from _creds import redact, resolve  # noqa: E402

from core.hermes_adapter import (  # noqa: E402
    PROVIDERS,
    HermesAdapter,
    HermesRefused,
    HermesUnavailable,
    search_synthetic_memory,
    synthetic_memory_context,
)

QUERY = "What is my observatory?"
EXPECTED = "Vela-101"
LOCAL_BASELINE_MS = 340_738  # qwen3:4b, measured 2026-12-14


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="ollama", choices=sorted(PROVIDERS))
    parser.add_argument("--model", default=None)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--profile", default="sahayak-bench", help="isolated Hermes profile")
    parser.add_argument("--native", action="store_true", help="run in-process, not via the gateway")
    args = parser.parse_args()

    print("== step 1: read-only synthetic memory search ==")
    hits = search_synthetic_memory(QUERY)
    for hit in hits:
        print(f"  {hit.key} = {hit.value}")
    context = synthetic_memory_context(QUERY)
    if not context:
        print("FAIL: synthetic memory returned no context")
        return 1

    prompt = (
        "Answer using ONLY the memory lines below. Do not call any tool. "
        "Reply in one short sentence.\n\n"
        f"MEMORY:\n{context}\n\nQUESTION: {QUERY}"
    )

    preset = PROVIDERS[args.provider]
    model = args.model or preset.model
    api_key = resolve(preset.api_key_env) if preset.api_key_env else None
    print(f"== step 2: one Hermes turn via provider={args.provider} model={model} ==")
    if preset.api_key_env:
        print(f"  key {preset.api_key_env} = {redact(api_key or '')}")

    started = time.perf_counter()
    try:
        adapter = HermesAdapter(
            provider=args.provider,
            model=args.model,
            timeout_seconds=args.timeout,
            profile=args.profile,
            native=args.native,
        )
        reply = adapter.ask(prompt, api_key=api_key)
    except HermesUnavailable as exc:
        print(f"FAIL: {exc}")
        return 1
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    print(f"  text        = {reply.text!r}")
    print(f"  tools_used  = {reply.tools_used}")
    print(f"  session_id  = {reply.session_id}")
    print(f"  exit_code   = {reply.exit_code}")
    print(f"  tokens      = {reply.tokens}")
    print(f"  wall_ms     = {elapsed_ms}")
    print(f"  local_baseline_ms = {LOCAL_BASELINE_MS} (qwen3:4b)")
    if elapsed_ms:
        print(f"  speedup_vs_local  = {LOCAL_BASELINE_MS / elapsed_ms:.2f}x")

    ok = reply.exit_code == 0 and EXPECTED in reply.text and not reply.tools_used

    print("== step 3: credential gate must refuse locally ==")
    refused = False
    try:
        adapter.ask("my password is hunter2", api_key=api_key)
    except HermesRefused as exc:
        refused = True
        print(f"  refused: {exc}")

    print()
    print(f"memory_answer_ok = {ok}")
    print(f"credential_gate_ok = {refused}")
    return 0 if ok and refused else 1


if __name__ == "__main__":
    raise SystemExit(main())
