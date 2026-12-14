"""Lead-controlled Model Bridge server for container acceptance runs.

Holds the ONLY provider key (from the owner's ACL-restricted bench file) and the
ONE persisted authorization ledger. Container workers authenticate with the
loopback token passed via their environment - never a provider key.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

from _creds import resolve  # noqa: E402

from core.api_budget import Price, RequestBudget  # noqa: E402
from core.model_bridge import (  # noqa: E402
    BridgeConfig,
    BridgeHTTPServer,
    BridgeServer,
    make_litellm_completer,
)

LEDGER = WT / "benchmarks" / "hermes" / "sprint_budget_v6.json"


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


def main() -> int:
    key = resolve("TOKEN_HARBOR_API_KEY")
    if not key:
        print("REFUSED: TOKEN_HARBOR_API_KEY absent", flush=True)
        return 2
    os.environ["TOKEN_HARBOR_API_KEY"] = key

    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    if not token:
        print("REFUSED: SAHAYAK_BRIDGE_TOKEN absent", flush=True)
        return 2

    budget = RequestBudget(
        max_requests=15,
        max_input_tokens=140_000,
        max_output_tokens=8_000,
        max_cost_usd=0.006,
        deadline_seconds=3_600.0,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=LEDGER,
    )
    if budget.expired:
        print(f"STOP: authorization expired ({LEDGER})", flush=True)
        return 1
    if not LEDGER.exists():
        budget._persist()  # record activation before any transmission
    print(f"bridge up: requests={budget.used_requests}/15", flush=True)

    recorder = _Recorder()
    # Thinking models (qwen3.7-flash) burn output tokens on reasoning; a 512
    # cap truncates them to empty completions (observed). Default raised and
    # configurable for future runs.
    max_out = int(os.environ.get("SAHAYAK_BRIDGE_MAX_OUTPUT", "2048"))
    config = BridgeConfig(
        token=token,
        port=8791,
        max_output_tokens=max_out,
        budget=budget,
    )
    server = BridgeHTTPServer(
        (config.host, config.port), BridgeServer(config, recorder).make_handler()
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        while True:
            time.sleep(5)
            state = json.loads(LEDGER.read_text(encoding="utf-8"))
            if state.get("used_requests", 0) >= 15:
                print("budget exhausted; stopping bridge", flush=True)
                break
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("bridge stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
