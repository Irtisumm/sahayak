# 22 Dec 2026 recovery fixes — release report

**Status: prepared, NOT deployed. Deployment requires owner authorization.**
Repository: `C:\Users\ASUS OLED\projects\sahayak-phase06` · previous production
deployment `1100ae04` · worker image `hermes-worker:zk4417-browser` (v12).

## Source package note

The named `Sahayak_Dec22_Fix.zip` (README_BN.md + ZCODE_APPLY.md) was not
present on this machine or attached to the session. The supplied
`Sahayak_Recovery_Kit.zip` covers the same incident (22 Dec 16:28–17:00 local,
08:28–09:00 UTC) and explicitly directs: reproduce from the actual tree,
implement the verified fix, keep production untouched, run the listed
acceptance checks. These fixes follow that contract and the incident evidence.

## Root causes (from production evidence)

Attempt 1 `task-b915561971ae4931` (08:28:38–08:45:10Z): worker exit 1 after
33 requests / 1.03 M input tokens — the session hit its context window
(`timed_out=false`, `auth_rc=0`); XLSX missing, Markdown plan verified →
partial delivered + automatic continuation. Attempt 2
`task-dc1219dbfc7a342b` (08:45:10–09:07:28Z): 50 requests / 2.20 M input
tokens, all deliverables validated, ended on the context window →
`validated_despite_context_reset` success with note.

1. **Duplicate start acknowledgement.** `apps/natural_language.py` resumed the
   task and returned a plain `TASK_ACK`, which `process_event` enqueued through
   the generic reply path, while `run_agent_task` enqueued its own durable
   `agent-task:<slug>:ack`. The owner received two identical "started" messages.
2. **Unbounded automatic continuation.** `_maybe_autocontinue` had a one-shot
   marker per *source task* but no durable chain bound and no strict-progress
   requirement: any verified artifact (including files inherited from the
   parent attempt) satisfied the trigger, so a continuation that produced
   nothing new could restart again.
3. **Duplicate artifact delivery.** The continuation manifest re-declared the
   seeded `usa_wholesale_business_plan.md`; delivery had no inherited-artifact
   inventory, so the owner received the same 25,163-byte file twice.
4. **No formula validation.** `_xlsx_parts` validated OOXML structure only; a
   workbook claiming formulas/calculations could pass with none.

## Fixes

| Area | Change |
|---|---|
| Single ACK owner | Resume path returns `AgentTaskAcknowledgement(TASK_ACK)`; `process_event` skips the generic reply, leaving the launcher's durable ack as the only one (`apps/natural_language.py`). |
| Bounded continuation | `apps/agent_tasks.py`: `_continuation_skip_reason()` requires a verified artifact that is **not** inherited from the parent and `continuation_depth < SAHAYAK_TASK_MAX_CONTINUATIONS` (default 1, clamped 0..3); `_maybe_autocontinue` logs the skip reason. |
| Durable chain depth | `apps/task_records.py`: `seed_resumed_state` writes `plan.continuation_depth = source.depth + 1` and `plan.inherited_hashes`; `TaskSnapshot` exposes both. |
| Duplicate artifacts | `_new_artifacts_only()` drops artifacts whose verified `(sha256, size)` match the inherited inventory; applied to success **and** partial delivery. Same name with new bytes is a genuine revision and is delivered. |
| Formula validation | `deploy/phase05-acceptance/run_acceptance.py`: `_xlsx_formula_issues()` — parses worksheet XML (stdlib only), requires ≥1 real formula when the owner asked for formulas/calculations, rejects empty/unbalanced formulas and formulas referencing their own cell (directly or via a range). New per-file check `custom:<file>:formulas`. |

Packaging: the host runner already ships `run_acceptance.py` and
`sandbox_checkpoint_task.py` into the sandbox on every run
(`_sandbox_script_sources` → `/opt/sahayak/run_acceptance.py`); the checkpoint
wrapper executes the shipped copy. Verified end-to-end below.

## Verification

- New tests: `tests/test_dec22_fixes.py` (16) covering the ACK contract
  (unit + full pipeline), continuation bounds/strict progress/chain depth,
  inherited-artifact filtering, formula validation (valid, missing,
  self-referencing, unbalanced, `validate_task` wiring) and runner packaging.
- Updated contract assertions in `tests/test_clarification_conversation.py`
  and `tests/test_task_clarify.py` (resume now yields zero generic replies).
- Focused regression: 193 passed.
- **Full suite: 1843 passed, 6 skipped, 0 failed** (414 s). `ruff check`,
  `ruff format --check`, `mypy apps/` clean.
- **Isolated end-to-end sandbox verification** (production container, temp
  runner at `/tmp/dec22-verify`, temp results dir, `_enqueue_payloads` patched
  to a no-op → zero Telegram sends, synthetic chat `qa-sandbox-verify-dec22`):
  - tiny task produced `/workspace/qa_total.xlsx` (4,906 B, sheet `Data`,
    real formula `SUM(B2:B3)`), worker exit 0, 6 requests, 57,469 input /
    1,617 output tokens;
  - manifest `ok=true`, validation checks:
    `custom:artifacts` 1/1, `custom:requested_xlsx` ok,
    `custom:qa_total.xlsx:xlsx` "OOXML parts ok",
    **`custom:qa_total.xlsx:formulas` "formula checks ok"**, `validation:all` ok;
  - proves the updated validator was packaged and actually executed by the
    Railway Sandbox; sandbox destroyed afterwards (`No active sandboxes`).
- Synthetic task/outbox rows removed; production service untouched (no deploy,
  no restart; only `/tmp` files on the container).

## Preservation

Architecture, service, volume, Telegram identity, worker v12, research proxy,
memory/skills, approvals and all four rolling API limits are unchanged. No new
infrastructure, subscriptions or paid services. The E2E run consumed 6 requests
(57 k input tokens) inside the existing 24 h budget.

## Remaining limitations

1. The named `Sahayak_Dec22_Fix.zip` was absent; the fix set follows the
   supplied recovery kit and evidence rather than that missing patch.
2. Continuation stops when an attempt produced no new verified artifact, even
   if a checkpoint advanced (conservative; avoids restart loops without proof).
3. Formula validation checks presence, syntax balance and self-references, not
   semantic correctness of the calculation or cached results (openpyxl stores
   no cached values).
4. Identical owner text within the same minute still maps to the same task slug
   (existing dedupe); distinct transport events remain distinct.
5. Post-deploy production verification is pending; the E2E used the deployed
   `1100ae04` orchestration with the new runner/validator files.

## Release readiness

Commit-ready. Deploy-dir refresh follows the commit. **Awaiting owner
authorization to deploy to `sahaya-prod`.**