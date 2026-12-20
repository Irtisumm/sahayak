# Sahayak — consolidated milestone report (2026-12-20)

Scope: the six-workstream sprint (Research/Browser, Agent Intelligence, Memory,
Coding, Self-Learning, Runtime/QA), the owner-authorized budget increase, the
seven-repository adoption register, and acceptance workflows A–J. All work is on
the existing architecture: one Railway service (`sahaya-prod`), SQLite on the
`/data/sahayak` volume, ephemeral Railway Sandboxes, the Token Harbor bridge, and
the existing Telegram identity. No new assistant, no second gateway, no
architecture change.

## 1. Owner-authorized budget increase (complete, verified)

Authorized rolling limits (window 86,400 s): 2,000 requests · 30,000,000 input
tokens · 1,500,000 output tokens · US$2.00.

| Layer | Where | State |
|---|---|---|
| Compiled ceilings | `benchmarks/hermes/bridge_serve.py` (`DAILY_MAX_*`) | 2000 / 30M / 1.5M / $2.00 |
| Bridge env (production) | `SAHAYAK_BRIDGE_MAX_*` | matches ceilings; env can only lower them |
| App budget env | `LLM_BUDGET_MAX_*`, `LLM_BUDGET_ROLLING_WINDOW_SECONDS=86400` | matches ceilings |
| Bridge marker | `/data/sahayak/state/authorization/rolling_authorization_20261218.auth.json` | re-signed with provenance; anti-tamper terms include window + all four caps |
| App marker | `/data/sahayak/state/llm_budget_state_20261218.auth.json` | re-signed with provenance |
| Historical usage | both ledgers | preserved (not reset) |

Live enforcement evidence:

- Bridge boot line: `sahayak bridge startup auth_id=2855c470… max_requests=2000
  max_input_tokens=30000000 max_output_tokens=1500000 max_cost_usd=2.0`.
  The anti-tamper check refuses boot unless the marker matches every one of
  those terms plus `rolling_window_seconds=86400`.
- Four independent refusal paths in `core/api_budget.py::reserve`
  (requests, input, output reservation, cost) — covered by
  `tests/test_api_budget.py`, `tests/test_rolling_budget.py`,
  `tests/test_phase06_*_budget.py` (74 tests green).
- Ledger accounting is preserved and genuinely rolling: usage observed moving
  from 581 → 545 requests as entries aged out of the 24 h window, with
  `created_epoch` and `auth_id` unchanged (eviction, not a reset).

## 2. Execution capability (the 07:18 failure and the general fix)

Root-cause chain for the failed Bengali research request is fully closed:
validator host check → transport → pids exhaustion → tool-call ceiling → wall
clock → budget markers. Two additional production defects were found and fixed
during this session's verification:

1. **Agent tasks were disabled in production.** `SAHAYAK_TASK_RESEARCH_PROXY`
   was set while the worker network was `bridge`; the configuration validator
   requires "no research proxy" on that profile, so `AgentTaskConfig.enabled`
   was `False` and every file-producing request was rejected before reaching a
   Sandbox. Removed the variable (Railway Sandboxes have their own egress) and
   verified `enabled True` live.
2. **The resolved bridge URL was never passed to the runner.** The app omitted
   `--bridge-url` whenever the configured value equalled the compiled default;
   the Sandbox runner has no default and fails preflight with "private bridge
   URL is invalid". The app now always passes `--network` and `--bridge-url`.

Runtime knobs now configurable and bounded: `SAHAYAK_TASK_TIMEOUT_SECONDS`
(300–3600, production 3000), `SAHAYAK_WORKER_MAX_TURNS` (16–240, production
100), `SAHAYAK_WORKER_PIDS_LIMIT` (128–1024, production 512),
`SAHAYAK_WORKER_UNATTENDED` (scoped unattended execution for reviewed tools
only; the owner approval gate is unchanged).

## 3. Seven-repository register

See `docs/phase07/SPRINT_REPO_REGISTER.md`. Adopted and live: scientific-writing
and citation-management (new), diagram-design and four defensive cybersecurity
packs (Phase 7B). Evaluated and not deployable without architecture change:
agentmemory, OpenViking. Applied at infrastructure level: browser-use (pids
exhaustion fix; harness upgrade target). Guidance adopted:
awesome-harness-engineering patterns.

## 4. Test and quality state

- `pytest tests` — 1764 passed, 6 skipped (symlink-only skips), 0 failed;
  `ruff check`, `ruff format --check`, and `mypy` clean on touched modules.
- Stale expectations that drifted during the sprint were corrected (pids 512,
  max-turns from configuration, internal-worker `NO_PROXY` list, Settings ↔
  `.env.example` mirror for `SAHAYAK_TASK_TIMEOUT_SECONDS`).

## 5. Acceptance workflows

Fill in from live runs: A (15 German public universities research package),
B (coding/expense app follow-up), plus previously verified C–J evidence.
