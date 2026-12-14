"""One-shot Gemini cloud smoke test — benchmark-only, never production.

Hard guarantees (each one is a gate in the code below):

* exactly ONE model call, and ``num_retries=0`` so a failure cannot re-send;
* bounded output (<= 64 tokens) and a 45 s timeout;
* synthetic prompt only — a module constant, never user or production memory;
* the API key is read from the owner's own environment, never from ``.env``
  (``_env_file=None`` semantics: this script constructs no ``Settings`` at all)
  and never printed;
* errors are sanitised: exception class + a key-redacted, truncated message;
* nothing is written anywhere — no DB, no memory, no files.

It deliberately does NOT go through ``core.models.llm_router`` so that a
benchmark run can never be confused with a production routing change.

Usage (owner machine, after setting the key locally):

    cp benchmarks/cloud/gemini-smoke.env.example benchmarks/cloud/.env.gemini-smoke
    # export GEMINI_API_KEY=...   (owner's own shell; never pasted into chat)
    GEMINI_SMOKE_AUTHORIZED=1 python benchmarks/cloud/smoke_gemini.py

Exit codes: 0 = call succeeded, 1 = call failed, 2 = refused (gate).
"""

from __future__ import annotations

import os
import time

from _creds import BENCH_ENV_PATH, redact, resolve, sanitize_error

# --- bounds: compile-time constants, not tunables ---------------------------
MAX_OUTPUT_TOKENS = 64
TIMEOUT_SECONDS = 45.0
SYNTHETIC_PROMPT = "Reply with exactly the token SMOKE-OK and nothing else."
DEFAULT_MODEL = "gemini/gemini-3.5-flash-lite"  # stable badge, free tier


def _refuse(message: str) -> None:
    print(f"REFUSED: {message}")
    raise SystemExit(2)


def main() -> None:
    # Gate 1: explicit per-run authorization, so a key alone is never enough.
    if os.environ.get("GEMINI_SMOKE_AUTHORIZED") != "1":
        _refuse(
            "set GEMINI_SMOKE_AUTHORIZED=1 to send the single smoke request "
            "(a key alone must never trigger an outbound call)"
        )

    # Gate 2: key from the env, else the owner-only git-ignored bench file.
    key = resolve("GEMINI_API_KEY")
    if not key:
        _refuse(f"GEMINI_API_KEY is not set (env or {BENCH_ENV_PATH.name})")

    model = os.environ.get("BENCH_GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL

    import litellm

    # Gate 3: no retries anywhere in the stack.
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

    print("RESULT: OK")
    print(f"  key_fingerprint = {redact(key)}")
    print(f"  model_requested = {model}")
    print(f"  model_returned  = {getattr(response, 'model', 'unknown')}")
    print(f"  latency_ms      = {elapsed}")
    print(f"  prompt_tokens   = {prompt_tokens}")
    print(f"  output_tokens   = {output_tokens}")
    print(f"  reply           = {text[:120]!r}")
    print(f"  exact_match     = {text == 'SMOKE-OK'}")
    print(f"  key_exposed     = {key in text}")  # must be False


if __name__ == "__main__":
    main()
