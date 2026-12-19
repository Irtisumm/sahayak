# Phase 7A Independent QA Plan

## Five Stage A completion criteria

1. Normal chat and control messages stay responsive during long tasks, with honest progress.
2. One real coding project is built, run/tested, previewed where supported, then updated in place by a follow-up instruction.
3. One real browser extraction workflow runs, and form preparation plus approval-controlled submission is validated on a test surface.
4. One real multi-source research report is generated and delivered by Sahayak with relevant official or primary-source URLs.
5. Interrupted work is preserved/recovered, cancellation stops further work and pending external actions, and existing production features, owner data and accounting remain intact.

## Current evidence

- Partial delivery and durable task records are implemented in `apps/agent_tasks.py` and `apps/task_records.py`; recovery helpers are in `apps/task_recovery.py`. Independent contract tests are in `tests/test_phase07_qa_contracts.py`; existing focused tests cover success, partial/failure manifests, cancellation flags, checkpointing and recovery decisions.
- Research evidence validation exists in `apps/research_evidence.py`. The recorded live research-routing run stopped at the source-attribution criterion and honestly reported no relevant source; no autonomous end-to-end multi-source Hermes report delivery is evidenced yet.
- Phase 7A foundation is deployed as production deployment `77dba969-07e8-422a-a07d-9476702398ab` (SUCCESS, one replica). QA runs offline only: no production, Railway, browser, network or credential access was used, so live responsiveness, owner-data and accounting continuity are not independently re-verified here.
- Independent contract tests pass for partial delivery, failure with empty/unrelated HTML, explicit owner-scoped partial task records, and source/path secrecy. The two defects found in the first QA pass are fixed: secret-shaped tokens in artifact filenames or parent paths are now excluded from both complete and partial delivery, and `docs/phase07/INTERFACES.md` now requires explicit Railway project/environment/service targeting.
- Focused suite: 273 passed, 2 POSIX-only skips. New modules cover durable task records, recovery decisions, project versions, browser-contract approval gating and research-evidence grading.

## Blockers

- **Browser automation:** no contained browser runtime or approved MCP browser server exists in the worker image; `apps/browser_contract.py` is a dry-run contract only (`docs/phase07/BROWSER_GAP.md`). Real navigation/extraction/form filling is not evidenced.
- **Persistent coding project:** `apps/project_workspace.py` provides the owner-scoped versioned store, but it is not yet wired into a live Hermes task / follow-up flow; no real in-place coding project is evidenced.
- **Autonomous research:** partial delivery and evidence grading exist, but no new autonomous multi-source Hermes report has been completed and delivered end-to-end yet. The 10-university PDF was manually produced by ZCode from official sources and delivered through the bot.
