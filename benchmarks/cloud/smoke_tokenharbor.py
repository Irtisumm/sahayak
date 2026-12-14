"""One-shot Token Harbor smoke test — budgeted, fail-closed, benchmark-only.

Verified from official docs (2026-12-14):
  * OpenAI-compatible endpoint: https://tokenharbor.ai/v1/chat/completions
  * auth: ``Authorization: Bearer thk_live_...``
  * a Pass subscription removes RPM/RPH limits (free: 60/min, 1800/hour)

NOT verifiable without the key: the model catalog (``GET /v1/models`` returns
401 unauthenticated), per-model prices, and tool-calling support. This script
therefore FAILS CLOSED until the owner supplies a specific model id AND its
per-million prices — an unpriced model is an unbudgetable model.

Usage (after the owner picks a model from the dashboard catalog):
    BENCH_TOKENHARBOR_MODEL=<id> \
    BENCH_TH_PRICE_IN=<usd-per-1M> BENCH_TH_PRICE_OUT=<usd-per-1M> \
    TOKENHARBOR_SMOKE_AUTHORIZED=1 python benchmarks/cloud/smoke_tokenharbor.py
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from _creds import BENCH_ENV_PATH, redact, resolve, sanitize_error

MAX_OUTPUT_TOKENS = 32
TIMEOUT_SECONDS = 45.0
SYNTHETIC_PROMPT = "Reply with exactly the token SMOKE-OK and nothing else."
BASE_URL = "https://tokenharbor.ai/v1"


def _refuse(message: str) -> None:
    print(f"REFUSED: {message}")
    raise SystemExit(2)


def _price(env: str) -> float:
    raw = os.environ.get(env, "").strip()
    if not raw:
        _refuse(f"{env} is required: an unpriced model cannot be budgeted (fail closed)")
    try:
        value = float(raw)
    except ValueError:
        _refuse(f"{env} must be a number (USD per 1M tokens)")
    if value < 0:
        _refuse(f"{env} must be >= 0")
    return value


def main() -> int:
    if os.environ.get("TOKENHARBOR_SMOKE_AUTHORIZED") != "1":
        _refuse("set TOKENHARBOR_SMOKE_AUTHORIZED=1 to send the single smoke request")

    key = resolve("TOKEN_HARBOR_API_KEY")
    if not key:
        _refuse(f"TOKEN_HARBOR_API_KEY is not set (env or {BENCH_ENV_PATH.name})")

    model = os.environ.get("BENCH_TOKENHARBOR_MODEL", "").strip()
    if not model:
        _refuse(
            "BENCH_TOKENHARBOR_MODEL is required: automatic model routing is not "
            "allowed — pick a specific low-cost tool-capable id from the catalog"
        )
    price_in = _price("BENCH_TH_PRICE_IN")
    price_out = _price("BENCH_TH_PRICE_OUT")

    from core.api_budget import BudgetedCompleter, Price, RequestBudget

    ledger = Path(__file__).resolve().parent / ".tokenharbor_smoke_ledger.json"
    budget = RequestBudget(
        max_requests=1,
        max_input_tokens=8_000,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        max_cost_usd=0.002,
        deadline_seconds=120.0,
        prices={model: Price(price_in, price_out)},
        state_path=ledger,
    )

    def _upstream(m: str, messages: list[dict[str, str]], max_tokens: int) -> dict[str, Any]:
        import litellm

        litellm.suppress_debug_info = True
        litellm.num_retries = 0
        response = litellm.completion(
            model=f"openai/{m}",  # OpenAI-compatible surface, explicit api_base
            messages=messages,
            api_key=key,
            base_url=BASE_URL,
            max_tokens=max_tokens,
            num_retries=0,
            timeout=TIMEOUT_SECONDS,
            drop_params=True,
        )
        message = response.choices[0].message
        usage = getattr(response, "usage", None)
        return {
            "message": {"role": "assistant", "content": message.content or ""},
            "finish_reason": getattr(response.choices[0], "finish_reason", None) or "stop",
            "usage": {
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
            },
        }

    messages = [{"role": "user", "content": SYNTHETIC_PROMPT}]
    completer = BudgetedCompleter(budget=budget, upstream=_upstream)
    started = time.perf_counter()
    try:
        result = completer(model, messages, MAX_OUTPUT_TOKENS)
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        detail = sanitize_error(str(exc), key)
        print(f"RESULT: FAILED after {elapsed} ms ({type(exc).__name__})")
        print(f"  detail (sanitised) = {detail}")
        raise SystemExit(1) from None

    elapsed = int((time.perf_counter() - started) * 1000)
    text = str(result["message"]["content"]).strip()
    usage = result["usage"]
    print("RESULT: OK")
    print(f"  key_fingerprint = {redact(key)}")
    print(f"  base_url        = {BASE_URL}")
    print(f"  model           = {model}")
    print(f"  latency_ms      = {elapsed}")
    print(f"  prompt_tokens   = {usage.get('prompt_tokens')}")
    print(f"  output_tokens   = {usage.get('completion_tokens')}")
    print(f"  reply           = {text[:120]!r}")
    print(f"  exact_match     = {text == 'SMOKE-OK'}")
    print(f"  budget          = {result.get('budget')}")
    print(f"  key_exposed     = {key in text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
