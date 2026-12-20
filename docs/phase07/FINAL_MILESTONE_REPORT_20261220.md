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

### A — 15 German public universities (research package)
Run 1 (`task-6060cb4410a81a82`, deployment 3c3fb780, 2026-12-20 07:49–08:02 UTC)
went through the real production path (Settings → Deps → AgentTaskConfig →
Railway Sandbox → bridge). Evidence kept in
`docs/phase07/acceptance/evidence/task-6060cb4410a81a82/`:

- `university_comparison.xlsx` (11,247 B) — valid OOXML, sheets `Universities`
  (15 universities × 13 columns) and `Summary` (key statistics). First time the
  Excel deliverable was actually produced by the worker.
- `raw_data.json` (8,734 B) — 15 universities with source URLs and per-source
  fetch errors (only 1 of 15 pages fetched cleanly in that run).
- `create_excel.py`, `manifest.json` (status `failed`, `hermes.exit_code=1`,
  77 requests, 785 s, `tool_errors=[write_file]`).

Root cause of that failure: `hermes.final_text` = "The model's action arrived
cut off partway through…", i.e. the 8,192-token per-response cap truncated a
large `write_file` action mid-JSON. Fixes: per-response cap raised to 16,384 in
the bridge, the Sandbox contract bound and the runner bootstrap; the runtime
guard now requires large deliverables to be written in several smaller appends.

Run 2 (`task-47c1dd8ddc8f0d8b`, deployment 163ac6a2, 08:05–08:19 UTC) then
produced and delivered the full package through Telegram (outbox rows
`partial:artifact:0..2` and the summary are `sent`):

- `report.pdf` 22,595 B — 11 pages, ReportLab, valid header/EOF/page objects;
  text extracted: universities (TUM/RWTH/Saarland), IELTS thresholds, 39 URLs.
- `university_comparison.xlsx` 9,591 B — 17 universities, sheets
  `Universities` + `Summary`, OOXML parts verified.
- `application_roadmap.md` 14,091 B — timeline, costs, APS/uni-assist steps.

Two quality defects remained, both now fixed by guard rules and verified in a
following run: Bengali runs in the PDF rendered as boxes (the worker image has
no Bengali font → the guard now requires an all-English PDF plus the Bengali
summary in Markdown), and the session still exhausted Hermes's context window
(1.44M input over 55 requests; per-page fetches filled the conversation → the
guard now mandates one batch-fetch script that emits a compact JSON and forbids
dumping whole pages). Run 5 (`task-842d176cd93a1fdf`, deployment d172f2f0, 09:04–09:16 UTC) delivered
the complete package through Telegram — all three outbox artifact rows are
`sent` (`application_roadmap.md`, `report.pdf`, `university_comparison.xlsx`):

- `report.pdf` 26,067 B — 15 pages, 26,539 extractable characters, 16
  university profiles, IELTS thresholds, 38 source URLs, zero box glyphs (the
  font rule worked: all-English PDF), 41 explicit `[unverified]` labels.
- `university_comparison.xlsx` 11,018 B — valid OOXML (header/EOF/page and
  OOXML-part checks all green).
- `application_roadmap.md` 20,625 B.

This satisfies the acceptance goal: **Sahayak independently produced and
delivered the requested PDF report, comparative Excel workbook and application
roadmap through its own research tools and Telegram outbox.** Honest residual
limitation: Hermes still exhausts its context window near the end of long
research sessions (896,735 input tokens over 32 requests in run 5), so the task
*record* closes as `failed` and delivery goes through the partial-delivery path
even when every requested file exists and is valid. Input usage per run
dropped 1.59 M → 0.90 M with the batching rule; closing the gap fully likely
needs an upstream Hermes compression fix, not more prompt guidance.

### B — coding project continuation

Production task `task-2b28149692365273` (expense-manager v2) was refused with
`SandboxRunError: sandbox active-state lock timed out`: the Sandbox runner
serializes create→exec→destroy because the in-image Railway CLI tracks a single
active sandbox. That is a deliberate constraint, not a defect; production
serializes earlier with `task_control` (owner gets a busy reply). The run was
re-queued after A finished.

Re-run `task-9efc4c36d7df8a63` (deployment d172f2f0, 09:23–09:29 UTC, 315 s,
32 requests, 556,948 input tokens, hermes exit 0) built and verified
expense-manager v2 and delivered 4 artifacts to Telegram:

- 7/7 tests pass (`test_output.txt`: add, total, category filter, CSV export,
  empty list, date-range filter, special-character round-trip).
- `npx tsc --noEmit` clean (`build_output.txt`), compiled `dist/` present.
- `PREVIEW.md` run instructions (npm start → http://localhost:3000), Bengali
  category labels in the UI.
- Evidence: `docs/phase07/acceptance/evidence/task-9efc4c36d7df8a63/`.

One defect found *because of* this run and fixed: the acceptance validator's
keyword scan read the runtime-guard boilerplate (which mentions PDF/Excel for
every task) and demanded a PDF + XLSX from the coding task, marking a genuinely
successful run `failed`. The scan now reads only the owner's own request
(deployment 9dec12f8).

## 5a. Deployments today (chronological)

| Deployment | Change |
|---|---|
| `94df669c` | Authorized budget ceilings + always-deliver guard |
| `ea4c3ec9` | `SAHAYAK_TASK_TIMEOUT_SECONDS=3000` |
| `4ba301f8` | Neutral egress wording + ceiling tests |
| `3c3fb780` | Always pass `--bridge-url` (restored agent tasks) |
| `163ac6a2` | 16k per-response output cap + chunked writes |
| `240c5853` | Context-budget + PDF-font rules |
| `6739f5f4` | Batch-research guard rule |
| `d172f2f0` | Concrete wall-clock budget in every task prompt |
| `9dec12f8` | Validator scans only the owner request |

## 6. Hosting impact

- One service (`sahaya-prod`) and one volume — unchanged. Sandboxes remain
  ephemeral and are destroyed on every exit path.
- `sahayak-research-proxy` exists as a separate private-only service from the
  capability sprint. It is not used by production Sandbox tasks (the bridge
  worker profile has its own egress); estimate ≈$1–3/month at its current
  idle footprint. Keep or delete is an owner decision.
- Per-task wall clock is now 3,000 s instead of 900 s. This changes no Railway
  plan dimension; it only allows longer Sandbox sessions (billed as before per
  Sandbox runtime).
- The budget increase changes provider spend only up to the authorized
  $2.00/24 h cap.

## 7. Remaining blockers and owner decisions

1. Worker source verification: in run A/1 only 1 of 15 official pages fetched
   cleanly from the Sandbox (some DNS failures inside the worker). Browser
   pages load, python fetches are intermittent. Recommended next step: add a
   DNS-level retry in the egress-fallback protocol, or point worker HTTP(S) at
   the deployed research-proxy (needs a proxy-aware Sandbox bootstrap).
2. Concurrency: one Sandbox task at a time by CLI design. Parallel work would
   need either multiple Task runner slots with explicit owner approval or
   project-level queuing.
3. Hermes Mobile/Desktop/Web App integration stays deferred (owner decision).

