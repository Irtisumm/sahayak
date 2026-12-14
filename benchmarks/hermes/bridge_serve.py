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

# Fixed acceptance ledgers remain untouched as audit evidence. Normal operation
# uses this separately activated rolling authorization; the launcher never mints
# or renews it and the activation marker binds every cap below.
DAILY_WINDOW_SECONDS = 86_400.0
DAILY_MAX_REQUESTS = 200
DAILY_MAX_INPUT = 4_000_000
DAILY_MAX_OUTPUT = 200_000
DAILY_MAX_COST = 0.10
LEDGER = WT / "benchmarks" / "hermes" / "daily_budget.json"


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
    ledger = LEDGER
    configured_ledger = os.environ.get("SAHAYAK_BRIDGE_LEDGER", "").strip()
    if configured_ledger:
        candidate = Path(configured_ledger).expanduser()
        if not candidate.is_absolute() or candidate.suffix.lower() != ".json":
            print("REFUSED: SAHAYAK_BRIDGE_LEDGER must be an absolute JSON path", flush=True)
            return 2
        ledger = candidate.resolve()
    marker = ledger.with_suffix(".auth.json")
    # These checks deliberately precede RequestBudget construction. Together
    # with expected_auth_id they make activation/recreation impossible even if
    # the ledger disappears during startup.
    if not ledger.is_file() or not marker.is_file():
        print(f"STOP: authorization ledger or marker missing ({ledger}); refusing", flush=True)
        return 2
    try:
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
        expected_auth_id = str(marker_data.get("auth_id") or "")
    except (json.JSONDecodeError, OSError, AttributeError):
        print("STOP: authorization marker is unreadable; refusing", flush=True)
        return 2
    if not expected_auth_id:
        print("STOP: authorization marker has no auth_id; refusing", flush=True)
        return 2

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
        max_requests=DAILY_MAX_REQUESTS,
        max_input_tokens=DAILY_MAX_INPUT,
        max_output_tokens=DAILY_MAX_OUTPUT,
        max_cost_usd=DAILY_MAX_COST,
        deadline_seconds=DAILY_WINDOW_SECONDS,
        rolling_window_seconds=DAILY_WINDOW_SECONDS,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=ledger,
        expected_auth_id=expected_auth_id,
    )
    if budget.exhausted or budget.remaining_requests <= 0:
        print(f"STOP: rolling authorization currently exhausted ({ledger})", flush=True)
        return 1
    print(f"bridge up: rolling requests={budget.used_requests}/{DAILY_MAX_REQUESTS}", flush=True)

    recorder = _Recorder()
    # Thinking models burn output tokens on reasoning, and native document
    # skills can emit sizeable tool arguments. A 2048-token response cap was
    # observed cutting a PDF action off mid-JSON; keep the rolling daily output
    # cap unchanged while allowing one complete native-skill action.
    max_out = int(os.environ.get("SAHAYAK_BRIDGE_MAX_OUTPUT", "8192"))
    print(f"bridge inference: per-response output cap={max_out}", flush=True)
    config = BridgeConfig(
        token=token,
        port=8791,
        max_output_tokens=max_out,
        budget=budget,
    )
    server = BridgeHTTPServer(
        (config.host, config.port),
        BridgeServer(config, recorder, expected_auth_id=expected_auth_id).make_handler(),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        while True:
            # Reservations fail closed at the active-window caps. Do not stop the
            # standing bridge: capacity returns as old usage ages past 24 hours.
            time.sleep(30)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("bridge stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
