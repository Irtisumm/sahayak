# Phase 06 — Live Cloud Acceptance Procedure

This procedure is for the isolated Railway Trial service `sahaya-trial` and a
fresh synthetic database/volume. It must never touch the laptop production bot,
production database, production memory, or production credentials.

## Current phase state (verified 2026-12-18)

- Service `sahaya-trial` is **online** (one replica) with real Telegram test-bot
  credentials (`@SahayakCloudTestBot`), `RAILWAY_TOKEN` project token, worker
  proxy enabled, checkpoint `sahaya-hermes-worker-v5`, and the approved rolling
  authorization active.
- The owner approved a new rolling 24-hour trial authorization:
  **300 requests / 10,000,000 input tokens / 500,000 output tokens / $1 maximum**,
  Token Harbor `qwen3.7-flash`. It is a **new separate** pair at
  `/data/sahayak/state/authorization/rolling_authorization_20261218.json` +
  `rolling_authorization_20261218.auth.json` (local backup
  `sahayak-backups/trial-authorization-approved-20261218`). The old
  `daily_budget.json`/`daily_budget.auth.json` and `llm_budget_state.json` were
  archived to `sahayak-backups/trial-authorization-20261216-final-archive/` and
  left untouched on the volume. Production ledger remains untouched.
- Current recorded usage after the Excel acceptance runs: **169 requests /
  2,207,090 input / 82,165 output / $0.07689** of the approved scope. App-side
  guard is also rolling 24h with matching caps and `expires_epoch=None` (12
  requests / 12,458 input / 5,725 output / $0.00112). Limits are never increased
  automatically.
- Fixed root cause of the Dec 18 normal-chat failure: the old app-side fixed
  deadline guard expired at 2026-12-17 16:50:11 UTC while `/start` bypassed the
  LLM. The app guard now uses `LLM_BUDGET_ROLLING_WINDOW_SECONDS=86400` with no
  fixed expiry; fixed and tested.
- Fixed root cause of the owner's failed Excel request (`task-b8494c71ea9b826e`):
  the worker produced a valid `monthly_expenses.xlsx` (8,540 bytes, OOXML checks
  passed) but Hermes hit its max-turn ceiling and exited 1 before emitting a
  summary; the runner treated that nonzero exit as fatal and the app sent a
  failure notice without delivering the workbook. Checkpoint v5 fixes this
  generically: a Hermes turn-limit exit with a concrete error frame still fails,
  but validated non-empty deliverables with no error frame are recovered and
  delivered with a deterministic summary when the model did not supply one. The
  custom-task prompt also asks for live spreadsheet formulas (no self-referencing
  ranges), a reopen verification pass, and cleanup of temporary helper scripts.
- **Passed live:** normal cloud chat reply; persistent memory learn/recall and
  recall after restart; autonomous research with real Wikipedia REST sources +
  valid PDF; portfolio website (`index.html/style.css/script.js`); Python CLI +
  pytest (4 passed); combined PDF + XLSX generation; Telegram document delivery
  with captions; learned skill create + reuse with persistence across restart;
  scheduled automation (`৯ * ৯` -> `[calculator] ফলাফল: 81`); restart
  persistence of DB/tasks/skills/schedules/outbox; Sandbox create/exec/destroy
  cleanup with zero active Sandboxes; final Excel acceptance through the normal
  event/Telegram outbox pipeline: monthly expense tracker (2 sheets, 12 SUM/SUMIF
  formulas), student attendance (10 percentage formulas), and inventory/profit
  calculator (2 sheets, 32 revenue/profit/summary formulas) — all reopened with
  openpyxl 3.1.5, zero self-referencing formulas, manifest SHA-256 matched, and
  all document outbox rows `sent`. The inventory rerun also exercised the live
  turn-limit recovery (Hermes exit 1 at the ceiling, validated workbook delivered)
  and the attendance rerun verified the corrected non-circular formula range.
- **Remaining external check:** the owner's independent real Telegram message
  and laptop-off verification. The service is left online for this; after the
  window stop it with `railway down --service sahaya-trial --yes`.
- **Verified backups (2026-12-18):** two integrity-audited backups exist —
  `sahayak-backups/production-bot-20261218/backup-20261218T135525Z-0ed6e64d`
  (original local bot DB, 47 files, SQLite integrity OK, 0 FK violations,
  disposable restore rehearsal OK) and
  `sahayak-backups/railway-trial-backup-20261218T135638Z-c647280a.tar`
  (910 KB, SHA-256 `da59df0941d2b66a8b6396e52a8e262a8da954ec24bc95e8feb501e32911629e`,
  76 files, SQLite integrity OK, restore rehearsal OK). No production cutover was performed.
- Optional Beacon Host / Cloudflare R2 live operations remain untested and
  separately gated.

## Laptop-off verification procedure

1. The Railway deployment stays online (single replica).
2. From the owner Telegram account, open `@SahayakCloudTestBot` and send a short
   message (`/start` or a Bengali question such as `তুমি কি ক্লাউডে চলছো?`).
3. Switch the laptop completely off; confirm the test bot replies on the phone
   while no laptop process is running.
4. Collect Railway logs / outbox evidence (status `sent`) and note the time.
5. After the window, stop the deployment to preserve Trial credit:
   `railway down --service sahaya-trial --yes`.

## Verification checklist against current live evidence

- Normal conversation: Token Harbor reply delivered (`outbox=sent`).
- Memory: learn/recall persisted; after restart recall still returned the saved
  city.
- Research: two live Wikipedia REST fetches succeeded and produced a valid PDF
  with both source URLs.
- Website/software: generated portfolio files passed HTML/CSS/JS checks; CLI
  generated 4 passing pytest tests.
- PDF/Excel/document: valid PDF + OOXML XLSX; manifest size/SHA-256 matched;
  Telegram summary and document outbox rows all `sent`. Three Excel acceptance
  workbooks reopened with openpyxl 3.1.5 and checked for sheets, formulas, data,
  and absence of self-referencing formulas.
- Skills: `acceptance-note-summarizer-v1/SKILL.md` persisted; reuse task returned
  three required bullets plus `SKILL-USED: acceptance-note-summarizer-v1`.
- Scheduled automation: one-time schedule triggered and delivered the calculator
  result without Token Harbor usage.
- Budget enforcement: rolling 24h window, app-side and bridge markers match
  approved caps, fixed expiry eliminated, 429 enforced on over-limit reserve.
- Local verification suite after the Excel fix: **1108 passed, 5 skipped**
  (platform-only skips), including six regression tests for turn-limit deliverable
  recovery and non-regression of genuine errors.
- Production cutover preparation is complete and documented in
  `deploy/railway/cutover-plan.md` (not executed). Original production DB audit,
  memory/preservation verification, zero trial-data overlap, rolling-budget
  continuity, exact source/worker preservation, and a single-poller cutover and
  rollback procedure are all recorded there.

## Cost guardrails

- Trial credit: $5 total; rolling inference ledger usage is **$0.07689** of the
  $1 cap, plus container and short Sandbox VM charges; monitor Railway usage.
- Service container: ~$0.33-$0.50/day at 0.25-0.5 vCPU / 0.5 GB RAM plus small
  volume; keep the service stopped outside test windows.
- Sandbox VM usage is metered at 2x container rates; tasks use bounded timeouts
  and destroy Sandboxes promptly.
- Token Harbor `qwen3.7-flash`: $0.03/1M input, $0.13/1M output; current trial
  scope remains **300 / 10,000,000 / 500,000 / $1 per rolling 24h**. Never exceed
  the authorized scope or edit/renew markers without explicit owner approval.
