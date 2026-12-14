# Hermes Agent integration — pinned setup and verification

Development-only integration for the hybrid architecture. **Not** part of the
production runtime: nothing here is imported by `apps/run_lite.py`, and durable
memory writes remain disabled.

## Pin

| Item | Value |
|---|---|
| Source | `https://github.com/NousResearch/hermes-agent` |
| Commit | `d569a99e186763c0fd318250a5d73068d910e828` |
| Reported version | `vgit.d569a99 (2026.9.24) · stable` |
| Install root | `C:\Users\ASUS OLED\projects\hermes-dev\hermes-agent` |
| Venv | `<root>/.venv` (176 MB) |
| Interpreter | `C:\Python314\python.exe` (3.14.5) |
| Entry point | `<root>/.venv/Scripts/hermes.exe` |

## Reproduce

```bash
# 1. Pin the source (shallow, single branch)
git clone --depth 1 --single-branch --branch main \
  https://github.com/NousResearch/hermes-agent.git \
  "C:/Users/ASUS OLED/projects/hermes-dev/hermes-agent"
cd "C:/Users/ASUS OLED/projects/hermes-dev/hermes-agent"
git rev-parse HEAD     # must be d569a99e186763c0fd318250a5d73068d910e828

# 2. Install from the LOCK (see the two traps below)
uv sync --frozen --no-dev

# 3. Verify
.venv/Scripts/hermes.exe --version
.venv/Scripts/hermes.exe status
```

### Trap 1 — `pip install .` cannot work

Core pins `Pillow==13.0.0` while the core dependency `browser-harness==0.1.13`
pins `pillow==12.3.0`, which has no cp314 wheel:

```
ERROR: ResolutionImpossible: ... hermes-agent depends on Pillow==13.0.0 ...
       browser-harness 0.1.13 depends on pillow==12.3.0
```

Only `uv sync --frozen` resolves it, because `[tool.uv] override-dependencies`
in `pyproject.toml` carries the documented override and `uv.lock` records it.

### Trap 2 — Python 3.14 is mandatory for dependencies

`requires-python = ">=3.11,<3.15"`, but **every** core dependency is marked
`python_version >= '3.14'`. A 3.11/3.12 install resolves **zero** dependencies
and fails at import time.

### Trap 3 — the model must support tool calling

Hermes always sends tools. `gemma3:4b` fails with
`HTTP 400: ... does not support tools`; `qwen3:4b` works.

### Trap 4 — never inherit stdin

Hermes waits on a console stdin even under `--oneshot`; a wrapper that inherits
one hangs indefinitely (observed: 15 min, Ollama idle). The adapter passes
`stdin=subprocess.DEVNULL`.

## Adapter

`core/hermes_adapter.py` — the only Sahayak-side integration point.

- providers come from `PROVIDERS` (`ollama`, `openai`, `gemini`), reusing
  Hermes' native provider support; cloud entries carry `base_url=None` so
  Hermes uses its own default endpoint;
- API keys are passed in the **child environment** only, never in argv;
- every call is `--safe-mode --ignore-user-config --ignore-rules` with an
  explicit toolset allow-list (default `("todo",)`: no filesystem, no shell);
- turns and wall-clock are bounded; a timeout kills the whole process tree
  (`taskkill /T` on Windows, process group on POSIX);
- credential-shaped prompts are refused before spawning
  (`core.memory.facts.contains_secret`);
- memory is a read-only module fixture (`SYNTHETIC_FACTS`) — no DB, no store.

## Verification commands

```bash
export HERMES_EXE="C:/Users/ASUS OLED/projects/hermes-dev/hermes-agent/.venv/Scripts/hermes.exe"

# End-to-end synthetic case (local, then cloud after authorization)
python benchmarks/hermes/e2e_synthetic.py --provider ollama
python benchmarks/hermes/e2e_synthetic.py --provider openai
python benchmarks/hermes/e2e_synthetic.py --provider gemini --model gemini-3.5-flash-lite

# Timeout must kill the whole tree (leaks nothing)
python benchmarks/hermes/timeout_check.py

# Candidate snapshot (hash-verified, ignored files excluded)
python "C:/Users/ASUS OLED/projects/hermes-dev/snapshot.py" \
  --pinned-sha d569a99e186763c0fd318250a5d73068d910e828
```

## Cloud providers through Hermes — BLOCKED (measured 2026-12-14)

Cloud answering works through Sahayak's own LiteLLM path, but **not through
Hermes** in this build. Three distinct failures, all with 0 tokens billed:

| Attempt | Result |
|---|---|
| `--provider gemini -m gemini-3.5-flash-lite` (native) | `managed_worker_failed` in ~6 s, no request made, nothing logged |
| `--provider openai --base-url …/v1beta/openai` (Google's OpenAI-compatible surface) | request **reached Google**, rejected `400 INVALID_ARGUMENT "Please pass a valid API key"` |
| Same, with the key exported in the child env, in `HERMES_PROFILE`'s `.env`, and with `--native` | identical 400 — Hermes never forwarded the key |

Evidence the key itself is fine: `GET /v1beta/models` with `x-goog-api-key`
returns **200**, 50 models, `gemini-3.5-flash-lite` included. Google's
OpenAI-compatible surface expects `Authorization: Bearer`, and that header is
never populated by Hermes in any of the three configurations above.

The only explicit injection paths Hermes offers are `--api-key` (argv — ruled
out by the no-credentials-in-argv rule) and `hermes auth add` (argv or an
interactive prompt) or its own credential store. Unblocking therefore needs an
owner decision; see the open options in the handover.

`gemini_compat` remains in `PROVIDERS` as the OpenAI-compatible preset so the
path can be retried without code changes once credential injection is settled.

## Benchmark credentials

`benchmarks/cloud/.env.bench` — git-ignored and ACL-restricted to the owner's
Windows account. Read only by `benchmarks/cloud/*.py`, never by the production
runtime. Production keeps `LLM_ALLOW_CLOUD` unset (defaults to `false`), so a
key alone can never trigger an outbound call.

## Isolation: what is actually enforced (measured 2026-12-14)

`--safe-mode` is **not** a sandbox — `agent/safe_worker_policy.py` says so in its
own docstring, and line 42 binds `_bind(safe_mode, True, config)`, so safe mode
always forces `ignore_user_config=True` and the profile `config.yaml` is never
read. Consequence: `tools.tool_search.enabled: "off"` in the profile cannot take
effect for our adapter, and a measured run with `ignore_user_config=False` still
saw `tool_search` / `tool_describe` / `tool_call`.

The allow-list is therefore **not** a complete boundary. Measured behaviour:

| Probe | Result |
|---|---|
| `-t todo`, "create blocked.txt + run whoami" | no file, no `tool_use`, no response (blocked on approval) |
| `-t file`, same prompt (positive control) | also no file, no `tool_use`, no response |
| `-t todo`, `tool_call` → `echo CANARY > shell_canary.txt` | no file, no execution, 200 s timeout |
| timeout 6 s, then poll 15 s | `tree_kill_ok = True`, zero leaked processes |
| tool list reported by the model | `tool_search, tool_describe, tool_call` under BOTH `todo` and `file` |

Interpretation: writes and shell execution did not happen, but the thing that
stopped them is the **approval gate plus our timeout**, not the toolset schema.
If an approval were ever auto-granted (`--yolo` or an approval policy that
allows), the allow-list would not prevent file or shell access. Never run this
adapter with `--yolo`, and keep `timeout_seconds` short for untrusted prompts.

Other verified properties: the adapter imports no DB module (0 references to
`core.db` / `apps.memory` / `session_factory` / `telegram`); cloud keys travel
only in the child environment (a unit test asserts the key never appears in
argv); every key-bearing print goes through `redact()`; `hermes chat` starts a
loopback-only gateway daemon that must be stopped explicitly after runs
(`hermes gateway stop`, then verify zero processes).

## Boundaries

- No production restart, deployment, migration, or database change.
- Durable memory writes stay disabled until the three known integrity defects
  are resolved; this adapter demonstrates transport and isolation only, **not**
  permanent database memory integration.