# Sahayak — reliability and capability closeout (2026-12-20)

Continuation of the verified 2026-12-20 milestone. Same architecture (one
Railway service `sahaya-prod`, SQLite on `/data/sahayak`, ephemeral Sandboxes,
Token Harbor bridge, one Telegram identity). Authorized rolling limits
unchanged: 2,000 requests / 30,000,000 input / 1,500,000 output / USD 2.00 per
86,400 s.

Note on execution: background specialist subagents could not start in this
session (all five, plus a trivial no-tool probe, stalled with zero model
requests for 15 minutes), so the five workstreams were executed sequentially by
the Main Agent with the same scopes and constraints.

## Deployed changes (deployment `bfd9e0f8`, SUCCESS, 11:38 UTC)

| Commit | Workstream | Change |
|---|---|---|
| `03cfe47` | Main | `scripts/refresh_deploy_dir.py` — archives with `core.autocrlf=false`, normalises CRLF defensively, verifies every extracted file byte-identical to its git blob (root cause of earlier CRLF entrypoint failures) |
| `bf7b1b5` | 1 | Honest finalization: validated deliverables + context-reset signature → `succeeded` with a note; partial work keeps partial delivery and schedules at most ONE seeded continuation (durable marker, `SAHAYAK_TASK_AUTOCONTINUE=0` kill switch). `RunnerManifest` keeps runner diagnostics (`hermes`, `validation`, `error`) as additive extras. DNS-retry guidance in the egress fallback |
| `8118800` | 2 | Noto Sans Bengali (SIL OFL 1.1) vendored: Regular/Bold static instances (141 KB each) + VF + OFL.txt + METADATA; `Dockerfile.browser` installs fontconfig, copies to `/usr/local/share/fonts/sahayak-bengali`, `fc-cache -f`, build-time `fc-list | grep -qi bengali` assertion; PDF-font guard embeds the font when present; .docx/.pptx structural validation; `docs/phase07/BENGALI_FONT_RUNBOOK.md` |
| `1b8a889` | 3 | Durable pending clarification in the existing `settings` table (`pending_clarification:<chat_id>`, 48 h TTL, no schema change); chat prompt emits `[CLARIFY]` marker; owner's next natural message resumes the original intent as an agent task; cancel words clear it. Natural-language approvals/pause/resume/cancel verified (existing module) |
| `b4cae56` | 4 | BM25-lite pure-Python scorer (`core/memory/bm25.py`) blended into `HybridMemoryRetriever` keyword scores (AgentMemory technique, no daemon/store); owner-approved skill promotion (`apps/skill_promotion.py`: explicit `approved=True`, no overwrite, provenance, 2 MB bound); register updated with technique-reuse notes for AgentMemory/OpenViking |
| `42981af` | 5 | `docs/reports/QA_CLOSEOUT_20261220.md` — budget, proxy, approvals, report-accuracy, expense-app and unfinished-item findings |

## Verification

- **Full suite**: `pytest tests` → **1,790 passed, 6 skipped, 0 failed** (26 new
  tests: context continuation, Bengali font assets, docx/pptx structure,
  clarifications, BM25 recall, skill promotion).
- **Deployed build** (`bfd9e0f8`): persistence audit `integrity_ok=true`,
  `startup_safe=true`, FK violations 0; bridge boot
  `max_requests=2000 max_input_tokens=30000000 max_output_tokens=1500000
  max_cost_usd=2.0`, per-response cap 16384; live `AgentTaskConfig.enabled
  True` (network bridge, timeout 3000); new modules importable in production.
- **Budget**: bridge 726/2,000 requests · 18.72M/30M input · 512,414/1.5M
  output · $0.6283/$2.00; app ledger 60 requests · $0.0106. `auth_id`s and
  window 86,400 s unchanged; no usage reset.
- **Research proxy**: alive (`listening on 10.226.191.239:3128; public HTTP and
  CONNECT/443 only`), idle (not wired to bridge-profile workers). Kept per
  owner instruction; ≈$1–3/month estimate. Recommend keep-idle until a
  proxy-aware sandbox bootstrap is approved.
- **QA findings**: the delivered university report is source-heavy (38 URLs,
  22 domains, ~16 official university domains, 41 `[unverified]` labels);
  flagged row "Hasso Plattner School (UNI Mannheim)" as not a public university
  and one unverified TU Berlin programme name. Expense-app v2 verified
  (7/7 tests, clean tsc, persistent JSON storage); missing `/workspace/CHANGELOG.md`.
- **Approval enforcement**: unchanged and green (24 tests across
  natural-language/gateway/worker).

## Unresolved limitations / remaining owner actions

1. **Bengali font checkpoint rebuild**: repo + image layer complete; the
   checkpoint (`sahaya-hermes-worker-v12`) is not yet built. Steps in
   `docs/phase07/BENGALI_FONT_RUNBOOK.md`; v11 remains the rollback target.
2. **Worker DNS flakiness** inside Sandboxes (some official hosts fail
   resolution; browser path works): guard now requires retry + batch scripts;
   routing worker HTTP(S) through the existing research proxy needs a
   proxy-aware sandbox bootstrap (not implemented).
3. **One Sandbox task at a time** (CLI single-active-sandbox constraint,
   unchanged by design).
4. Unfinished from the previous sprint: live in-place project v2 edit,
   production `/taskpause` command-path proof, browser-harness 0.1.16 upgrade,
   one live diagram-design task.
5. Hermes Mobile/Desktop/Web App integration stays deferred.
