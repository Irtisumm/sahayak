"""Lead-controlled Model Bridge server for container acceptance runs.

Holds the ONLY provider key (from the owner's ACL-restricted bench file) and the
ONE persisted authorization ledger. Container workers authenticate with the
loopback token passed via their environment - never a provider key.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))

try:  # Local dev uses the ACL-restricted bench resolver; cloud images use env secrets.
    from _creds import resolve
except ModuleNotFoundError:

    def resolve(name: str) -> str:  # type: ignore[misc]
        return os.environ.get(name, "").strip()


from core.api_budget import Price, RequestBudget  # noqa: E402
from core.model_bridge import (  # noqa: E402
    BridgeConfig,
    BridgeHTTPServer,
    BridgeServer,
    make_litellm_completer,
)

# Fixed acceptance ledgers remain untouched as audit evidence. Normal operation
# uses this separately activated rolling authorization; the launcher never mints
# or renews it and the activation marker binds every cap below. These are the
# owner-approved ceilings; env overrides may only lower them.
DAILY_WINDOW_SECONDS = 86_400.0
# Owner-authorized rolling ceilings (2026-12-20). Environment values may only
# LOWER these; raising them again requires explicit owner approval.
DAILY_MAX_REQUESTS = 2000
DAILY_MAX_INPUT = 30_000_000
DAILY_MAX_OUTPUT = 1_500_000
DAILY_MAX_COST = 2.0
LEDGER = WT / "benchmarks" / "hermes" / "daily_budget.json"


@dataclass(frozen=True, slots=True)
class BridgeLimits:
    max_requests: int
    max_input_tokens: int
    max_output_tokens: int
    max_cost_usd: float


def bridge_limits_from_env(env: dict[str, str] | None = None) -> BridgeLimits:
    """Return the active rolling cap; env may only lower the approved ceilings."""
    source = os.environ if env is None else env

    def lower_int(name: str, default: int) -> int:
        raw = source.get(name, "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
        if value < 1 or value > default:
            raise ValueError(f"{name} must be between 1 and {default}")
        return value

    max_requests = lower_int("SAHAYAK_BRIDGE_MAX_REQUESTS", DAILY_MAX_REQUESTS)
    max_input = lower_int("SAHAYAK_BRIDGE_MAX_INPUT_TOKENS", DAILY_MAX_INPUT)
    max_output = lower_int("SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS", DAILY_MAX_OUTPUT)
    raw_cost = source.get("SAHAYAK_BRIDGE_MAX_COST_USD", "").strip()
    if raw_cost:
        try:
            max_cost = float(raw_cost)
        except ValueError as exc:
            raise ValueError("SAHAYAK_BRIDGE_MAX_COST_USD must be a number") from exc
        if not math.isfinite(max_cost) or max_cost <= 0 or max_cost > DAILY_MAX_COST:
            raise ValueError(f"SAHAYAK_BRIDGE_MAX_COST_USD must be > 0 and <= {DAILY_MAX_COST}")
    else:
        max_cost = DAILY_MAX_COST
    return BridgeLimits(
        max_requests=max_requests,
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        max_cost_usd=max_cost,
    )


def bridge_host_from_env() -> str:
    """Bind loopback locally or one explicit VPS gateway IP; never a wildcard."""

    raw = os.environ.get("SAHAYAK_BRIDGE_HOST", "127.0.0.1").strip()
    try:
        host = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError("SAHAYAK_BRIDGE_HOST must be one explicit IP address") from exc
    if host.is_unspecified or host.is_multicast:
        raise ValueError("SAHAYAK_BRIDGE_HOST refuses wildcard/multicast listeners")
    return str(host)


PRODUCTION_VISIBLE_MODEL = "sahayak-qwen37-flash"


def bridge_visible_model_from_env() -> str:
    """Return the single Hermes-visible model fixed to Token Harbor qwen3.7-flash."""

    raw = os.environ.get("SAHAYAK_BRIDGE_VISIBLE_MODEL", PRODUCTION_VISIBLE_MODEL).strip()
    if raw != PRODUCTION_VISIBLE_MODEL:
        raise ValueError(
            "SAHAYAK_BRIDGE_VISIBLE_MODEL is fixed to "
            f"{PRODUCTION_VISIBLE_MODEL!r} (Token Harbor qwen3.7-flash), got {raw!r}"
        )
    return raw


class _Recorder:
    def __init__(self) -> None:
        self.usage: list[dict[str, int]] = []
        self._inner = make_litellm_completer()

    def __call__(
        self,
        route: Any,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: Any,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        result = self._inner(route, messages, max_tokens, tools, tool_choice)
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

    try:
        limits = bridge_limits_from_env()
    except ValueError as exc:
        print(f"REFUSED: {exc}", flush=True)
        return 2
    budget = RequestBudget(
        max_requests=limits.max_requests,
        max_input_tokens=limits.max_input_tokens,
        max_output_tokens=limits.max_output_tokens,
        max_cost_usd=limits.max_cost_usd,
        deadline_seconds=DAILY_WINDOW_SECONDS,
        rolling_window_seconds=DAILY_WINDOW_SECONDS,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=ledger,
        expected_auth_id=expected_auth_id,
    )
    if budget.exhausted or budget.remaining_requests <= 0:
        print(f"STOP: rolling authorization currently exhausted ({ledger})", flush=True)
        return 1
    print(f"bridge up: rolling requests={budget.used_requests}/{limits.max_requests}", flush=True)

    recorder = _Recorder()
    # Thinking models burn output tokens on reasoning, and native document
    # skills can emit sizeable tool arguments. A 2048-token response cap was
    # observed cutting a PDF action off mid-JSON; keep the rolling daily output
    # cap unchanged while allowing one complete native-skill action.
    max_out = int(os.environ.get("SAHAYAK_BRIDGE_MAX_OUTPUT", "16384"))
    print(f"bridge inference: per-response output cap={max_out}", flush=True)
    try:
        host = bridge_host_from_env()
        visible_model = bridge_visible_model_from_env()
    except ValueError as exc:
        print(f"REFUSED: {exc}", flush=True)
        return 2
    print(f"bridge inference: single Hermes-visible model={visible_model}", flush=True)
    config = BridgeConfig(
        token=token,
        host=host,
        port=8791,
        max_output_tokens=max_out,
        budget=budget,
        visible_models=frozenset({visible_model}),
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
