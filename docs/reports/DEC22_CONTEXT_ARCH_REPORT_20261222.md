# 22 Dec 2026 — Context-aware execution architecture: implementation & verification report

**Status: prepared, NOT deployed. Deployment requires owner authorization.**
Repository: `C:\Users\ASUS OLED\projects\sahayak-phase06` · base commit `86e43f1`
(accepted fixes preserved) · worker checkpoint `sahaya-hermes-worker-v12`
unchanged · all four rolling API limits unchanged.

## 1 · Context-aware execution architecture

- **Stage protocol in the worker contract** (`deploy/phase05-acceptance/run_acceptance.py`,
  `STAGE_STATE_PROTOCOL`): every custom task prompt and every resume prompt
  (`apps/task_recovery.py`) now requires a durable working-memory directory
  `/workspace/state/`:
  - `requirements.json` — the owner's complete, unchanged request (the app
    seeds it verbatim for every attempt; never a summary);
  - `progress.json` — bounded stages (`requirements → research → synthesis →
    artifacts`), statuses, `remaining`, `completed_outputs`, `updated_at`;
  - `sources.jsonl` — one compact line per source (≤ 600-char summary),
    written after every batch of ≤ 3-4 sources — proactive checkpointing
    before the context fills;
  - `workbook_spec.json` — structured data for deterministic rendering.
  - Explicit context-hygiene rules: never paste/re-read whole pages or
    deliverables; on a restart continue from the first unfinished stage and
    never re-fetch URLs already in `sources.jsonl`.
- **State never leaves the task**: `scan_collected_files` excludes top-level
  `state/` (and `seed/`); `snap_state()` summarizes stages, counts and a
  stage signature into `manifest.state`; the app stores it via
  `task_records.record_task_state` and also filters internal state paths in
  `_telegram_delivery_artifacts` (defense in depth).
- **Checkpoint carry-over**: `_stage_resume_seed` copies `state/`
  (requirements, progress, sources, workbook spec/result) plus verified
  artifacts into the seed workspace; the continuation receives the full
  working memory.
- **Resume prompt** explicitly names the seeded state files and instructs
  resuming only unfinished work, leaving completed research intact.

## 2 · Deterministic artifact generation

- New `deploy/phase05-acceptance/sahayak_workbook.py` (shipped to
  `/opt/sahayak/sahayak_workbook.py` and copied into `/workspace/state/` in the
  worker container): builds `.xlsx` from a validated JSON spec with openpyxl —
  multiple worksheets, editable-input styling, live formulas (whitelisted
  functions, cell/range and cross-sheet references), number formats, widths,
  freeze panes, dropdown validations, `Sources` and `Assumptions` sheets,
  reopen-verification with formula round-trip.
- **Safety**: plain `*.xlsx` output names only; unknown spec keys rejected;
  non-finite numbers / oversized values rejected; formula injection blocked
  (`=`-prefixed text is stored as an explicit string, never a formula);
  formulas limited to a safe grammar (no external/structured refs, balanced
  parentheses, no self-referencing cell). Violations exit 2 and write nothing.
- **Zero-LLM-call rendering hook**: after the worker session ends — including
  after a context-window exit — `run_live_task` runs the generator with
  `--if-missing` on `state/workbook_spec.json` inside the worker container
  (script copied to `/workspace/state/sahayak_workbook.py` because the v12
  image's UID 10001 cannot create `/opt/sahayak`). An existing valid workbook
  is kept; a missing/corrupt/self-referencing one is regenerated from the
  saved spec. Evidence note recorded in the manifest
  (`deterministic_workbook_skipped_existing_valid` / `_generated` /
  `_invalid_spec` / `_copy_failed`).
- Direct openpyxl generation remains allowed for advanced requirements.

## 3 · Durable recovery

- **Atomic claim**: `task_records.autocontinue_started` now inserts a durable
  `settings` claim row (`autocontinue:<source>`) with
  `INSERT … ON CONFLICT DO NOTHING` (SQLite) before any staging work — two
  concurrent workers or a restart race cannot schedule two continuations.
  `release_autocontinue` undoes the claim if staging fails.
- Continuation-depth bound (`SAHAYAK_TASK_MAX_CONTINUATIONS`, default 1,
  0..3) and strict-progress rule preserved; **validated checkpoint progress is
  now recognized**: a new `stage_signature` with stages advanced past the
  inherited set also qualifies, while an unchanged/inherited-only checkpoint
  stops with `no_verified_new_progress`.
- Duplicate artifact delivery filter and dedupe-key stability preserved;
  resume acknowledgement now names completed/remaining stages.

## 4 · Notifications and clarification

- **Timer spam removed**: `_send_progress_updates` no longer emits 60 s
  ticks. A single informative notice is sent after
  `SAHAYAK_TASK_LONG_RUNNING_NOTICE_SECONDS` (default 900 s), once per attempt.
  Meaningful stage updates: the resume acknowledgement lists completed and
  pending stages; `/taskstatus` shows stage progress and source counts;
  durable progress entries remain.
- **No silent truncation of owner requirements**: clarification intent
  500 → 8,000 chars, answers 2,000 → 8,000 chars, questions 400 → 900 chars
  (matching `task_clarify`), worker-extracted questions 400 → 900 chars;
  Telegram `split_text` verified to preserve a 4,096-char message intact and
  split longer messages losslessly.

## 5 · Verification evidence

- **Tests**: new `tests/test_context_architecture.py` (26 tests): generator
  (multi-sheet formulas, injection, 10 unsafe-spec rejections, skip/repair of
  corrupt and self-referencing workbooks), state exclusion + manifest state,
  protocol prompt, hook result mapping, internal-artifact filtering, stage
  resume ack, checkpoint-progress continuation, concurrent atomic claim,
  state carry-over, long clarification preservation (2,336+ / 3,000+ chars),
  4,096-char Telegram message, `/taskstatus` stages, and the staged simulation.
- **Staged complex-task simulation** (`test_complex_research_task_recovers_from_injected_context_exhaustion`,
  controlled fixtures, multi-sheet formula workbook, real generator and real
  `validate_task`; simulated context exhaustion during research and again
  during artifact generation):
  - 2 attempts (initial + one bounded continuation; chain depth 1), 15 model
    requests total, 570,000 input / 12,000 output tokens recorded, **0 generator
    LLM calls**, 6 outbox payloads;
  - deliverables exactly `research_notes.md` (attempt 1, partial) and
    `research_plan.xlsx` (attempt 2) — no duplicate attachments, no state JSON
    delivered; 2 acknowledgements (one per attempt, resume ack lists stages);
    no timer messages; honest context-limit note on the success summary;
    workbook reopened with 5 sheets and cross-sheet formulas.
- **Live isolated sandbox acceptance** (production container, temp runner
  `/tmp/dec22-ctx`, controlled fixture dataset seeded in `state/fixtures.json`,
  zero Telegram sends via patched outbox, synthetic task row removed):
  - worker v12: exit 0, **15 requests, 278,512 input / 7,135 output tokens,
    285 s**;
  - manifest `status=completed`, `ok=true`; validation:
    `custom:artifacts` 2/2, `custom:requested_xlsx` ok,
    `custom:research_plan.xlsx:xlsx` ok, `custom:research_plan.xlsx:formulas`
    **ok**, `validation:all` ok; artifacts = `research_plan.xlsx` (8,562 B) +
    `research_summary.md` (1,405 B) — `state/` excluded;
  - `evidence_notes: ["deterministic_workbook_skipped_existing_valid"]` — the
    post-session hook ran in the real sandbox and confirmed the rendered
    workbook valid;
  - workbook inspection: sheets `Inputs, Scenarios, Summary, Sources,
    Assumptions`, **26 live formulas** (e.g. `=ROUND(D2*$A$1,2)`,
    `=IF(D2=0,"",ROUND(I2/D2*100,2))`, cross-sheet `=$B$3`), headers present;
  - `state`: all 4 stages `done` with summaries, 4 sources,
    `has_requirements=true`, `has_workbook_spec=true`, stage signature set.
  - Earlier live runs surfaced and fixed real defects: the formula validator
    caught a worker-authored self-referencing formula (`formula in B2
    references its own cell`, run 2 → partial delivery); run 4 exposed
    `workbook_generator_copy_failed` (UID 10001 `/opt` write) → generator moved
    to `/workspace/state/`.
- **Regression**: full suite **1870 passed, 6 skipped, 0 failed** (448 s);
  `ruff check` and `mypy apps/ core/` clean. (3 touched files are not
  `ruff format --check`-clean — cosmetic only; no behaviour impact.)
- **Preservation**: worker v12 image, Railway service/volume, DB, memory,
  skills, approvals, research proxy and all four API limits untouched; no
  deploy or restart performed; production temp files and synthetic DB rows
  removed; no active sandboxes. The four live acceptance runs consumed
  ~1.28 M input tokens in total, inside the existing rolling budget.

## 6 · Remaining limitations

1. **Mid-session streaming**: the sandbox `exec` is blocking, so live stage
   changes inside a single attempt are not pushed to Telegram mid-run; stage
   updates reach the owner at attempt/continuation boundaries (`ack` with
   stages, `/taskstatus`) plus one bounded long-running notice after 900 s.
2. **Prompt adherence**: the worker is guided by the protocol; run 3 showed it
   can still hand-write a workbook instead of using the generator. Output is
   validated regardless (formula checks), and the hook repairs from a valid
   spec when available; with no spec it cannot render (reported as
   `invalid_spec` in evidence notes, not delivered).
3. **Formula validation scope**: structural/syntax/self-reference only — it
   does not evaluate calculation semantics or cached values (openpyxl writes
   none).
4. **Live exhaustion injection**: a real Hermes context reset cannot be forced
   deterministically in a live sandbox; the recovery scenario is verified by
   the deterministic simulation using the exact production frame/manifest
   behaviour, while the live run verified the new protocol, generator,
   validator and hook end-to-end.
5. Continuation budget defaults to 1 (env-tunable 0..3); checkpoint-only
   progress (no new artifact, no advanced stage signature) deliberately stops.

## 7 · Release readiness

Commit + deploy-dir refresh prepared. **Awaiting owner authorization before
deploying to `sahaya-prod`.**

## 8 · Deployment record (2026-12-22, owner-authorized)

- **Active deployment:** `cb82f313-94f7-4746-8539-67df618ab401` (SUCCESS)
  from commit `53ebc01` (91aa120 + Railway image packaging fix for
  `sahayak_workbook.py`). First deployment `91e797ab-16fc-464d-a39e-31136826542a`
  of 91aa120 went SUCCESS but post-deploy verification found the workbook
  generator absent from `/app`; the Dockerfile COPY line was added and the
  service redeployed; `91e797ab` is REMOVED.
- **Rollback point:** previous deployment `905060c9-e019-4e40-8fcd-a6e8aea5b2d5`
  (source era of `1100ae04`), restorable with `railway down`; DB backup
  `/data/sahayak/backups/pre-91aa120-20261222-125445Z.db` (1,830,912 B,
  sha256 `ba6d884c…`, integrity ok, counts match).
- **Post-deploy verification:** all 7 deployed source files match HEAD blobs;
  DB integrity ok and all table counts identical to pre-deploy (tasks 51,
  outbox 574, messages 20, events 239, approvals 6 approved, settings 6,
  memory_chunks 180, memory_facts 26); one `apps.run_lite` process and one
  supervisor; poller/dispatcher/scheduler running with 0 errors; agent tasks
  enabled; research proxy and bridge URL unchanged; checkpoint
  `sahaya-hermes-worker-v12` present (v2..v12 preserved); four rolling limits
  and ledger unchanged (2000/30M/1.5M/$2.0/86400 s, per-response 16,384).
- **Behavioural acceptance (isolated replay of the 22 Dec Bengali Amazon
  request, synthetic chat `qa-isolated-replay-cb82f313`, scheduler stubbed for
  the resume step):** gate decided `ask=True questions=4` with owner context;
  4 Bengali questions delivered; full original intent persisted; zero tasks,
  outbox rows, events or sandbox dirs created; resume returned
  `AgentTaskAcknowledgement` (single ack owner) and scheduled once with the
  full 410-char original request, all four deliverables, answers and the
  no-repeat clause; pending cleared; second answer did nothing; all production
  counts/dirs unchanged afterwards; temporary settings removed.
- **API usage after verification:** rolling 24 h 367/2000 requests,
  10,711,538/30,000,000 input tokens, 373,515/1,500,000 output tokens,
  $0.36990/$2.00, 4,419 ledger events (+1 request / 1,422 input tokens for the
  isolated clarify decision).
