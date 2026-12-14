"""One-shot OpenAI cloud smoke test — benchmark-only, never production.

Same hard guarantees as ``smoke_gemini.py``:

* exactly ONE model call, ``num_retries=0``;
* bounded output (<= 32 tokens) and a 45 s timeout;
* synthetic prompt only — a module constant;
* the key is read from the env or the owner-only ``.env.bench`` and is never
  printed (only :func:`_creds.redact` output appears);
* errors are sanitised: exception class + key-redacted, truncated message;
* nothing is written anywhere.

Model choice (verified 2026-12-14 against the official pricing page):
``gpt-4o-mini`` at $0.15 input / $0.60 output per 1M tokens — the cheapest
current OpenAI model with published token pricing. Endpoint and auth verified
from the API reference: ``https://api.openai.com/v1`` with
``Authorization: Bearer <key>``. No custom base URL is passed, so LiteLLM uses
its own OpenAI default and no other provider's endpoint can be reached.

Usage:
    OPENAI_SMOKE_AUTHORIZED=1 python benchmarks/cloud/smoke_openai.py

Exit codes: 0 = call succeeded, 1 = call failed, 2 = refused (gate).
"""

from __future__ import annotations

import os
import time

from _creds import BENCH_ENV_PATH, redact, resolve, sanitize_error

MAX_OUTPUT_TOKENS = 32
TIMEOUT_SECONDS = 45.0
SYNTHETIC_PROMPT = "Reply with exactly the token SMOKE-OK and nothing else."
DEFAULT_MODEL = "openai/gpt-4o-mini"

# USD per 1M tokens, from the official OpenAI pricing page (verified 2026-12-14).
PRICE_INPUT_PER_M = 0.15
PRICE_OUTPUT_PER_M = 0.60


def _refuse(message: str) -> None:
    print(f"REFUSED: {message}")
    raise SystemExit(2)


def main() -> None:
    if os.environ.get("OPENAI_SMOKE_AUTHORIZED") != "1":
        _refuse(
            "set OPENAI_SMOKE_AUTHORIZED=1 to send the single smoke request "
            "(a key alone must never trigger an outbound call)"
        )

    key = resolve("OPENAI_API_KEY")
    if not key:
        _refuse(f"OPENAI_API_KEY is not set (env or {BENCH_ENV_PATH.name})")

    model = os.environ.get("BENCH_OPENAI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL

    import litellm

    litellm.suppress_debug_info = True
    litellm.num_retries = 0
    litellm.request_timeout = TIMEOUT_SECONDS

    messages = [{"role": "user", "content": SYNTHETIC_PROMPT}]
    started = time.perf_counter()
    try:
        response = litellm.completion(
            model=model,
            messages=messages,
            api_key=key,
            max_tokens=MAX_OUTPUT_TOKENS,
            timeout=TIMEOUT_SECONDS,
            num_retries=0,
            drop_params=True,
        )
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        detail = sanitize_error(str(exc), key)
        print(f"RESULT: FAILED after {elapsed} ms ({type(exc).__name__})")
        print(f"  detail (sanitised) = {detail}")
        raise SystemExit(1) from None

    elapsed = int((time.perf_counter() - started) * 1000)
    text = str(getattr(response.choices[0].message, "content", "") or "").strip()
    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    cost = (prompt_tokens / 1_000_000) * PRICE_INPUT_PER_M + (
        output_tokens / 1_000_000
    ) * PRICE_OUTPUT_PER_M

    print("RESULT: OK")
    print(f"  key_fingerprint = {redact(key)}")
    print(f"  model_requested = {model}")
    print(f"  model_returned  = {getattr(response, 'model', 'unknown')}")
    print(f"  latency_ms      = {elapsed}")
    print(f"  prompt_tokens   = {prompt_tokens}")
    print(f"  output_tokens   = {output_tokens}")
    print(f"  reply           = {text[:120]!r}")
    print(f"  exact_match     = {text == 'SMOKE-OK'}")
    print(f"  estimated_cost  = ${cost:.8f} USD")
    print(f"  key_exposed     = {key in text}")  # must be False


if __name__ == "__main__":
    main()
