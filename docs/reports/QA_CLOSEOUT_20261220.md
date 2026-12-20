# Independent QA closeout — 2026-12-20

Scope: reliability/capability closeout sprint. All checks were read-only against
production `sahaya-prod` (project nurturing-embrace) plus local test runs and
the stored acceptance evidence under `docs/phase07/acceptance/evidence/`.

## 1. Rolling API budget — PASS

| Dimension | Authorized | Live value (ledger) |
|---|---|---|
| Requests / 24 h | 2,000 | 738 used (bridge) |
| Input tokens | 30,000,000 | 18,752,977 used |
| Output tokens | 1,500,000 | 519,326 used |
| Cost | USD 2.00 | 0.6301 used |
| Window | 86,400 s | 86,400.0 |

App-side ledger (chat path) is separate and unchanged: 60 requests, 172,851
input, 41,684 output, $0.0106, window 86,400 s. Marker anti-tamper boot line
verified earlier: `max_requests=2000 max_input_tokens=30000000
max_output_tokens=1500000 max_cost_usd=2.0`. No usage was reset; both ledgers
keep their original `auth_id` and rolling timestamps.

## 2. Research proxy — ALIVE, IDLE (recommend KEEP for now)

- Service `sahayak-research-proxy`, deployment `3a776cd5` SUCCESS, one replica.
- Log: `[research-proxy] listening on 10.226.191.239:3128; public HTTP and
  CONNECT/443 only` — binds a single private interface, refuses non-public
  targets; it is not reachable publicly.
- Production tasks do **not** use it: `SAHAYAK_TASK_RESEARCH_PROXY` is unset
  because the bridge worker profile requires no proxy (setting it silently
  disables agent tasks; see §6). Sandboxes have their own egress.
- Cost basis: one always-on tiny replica with no public domain — Railway
  usage-based billing, estimated ≈$1–3/month. It becomes necessary only if
  sandbox egress is later routed through a controlled proxy (requires
  proxy-aware sandbox bootstrap; not implemented). Owner asked to keep it
  during evaluation — keep as-is, re-evaluate after the next research run.

## 3. Approval enforcement — PASS (existing tests)

Natural-language owner controls exist in `apps/natural_language.py`
(`handle_owner_text`): approve/reject pending approvals, pause/resume/cancel
active tasks, with an ordinal disambiguation path when several are pending and
a refusal to guess. Approval gate tests remain green in the focused run
(`tests/test_natural_language.py`, `tests/test_gateway.py`,
`tests/test_worker.py`: 24 passed). No weakening of the gate was introduced;
`forbidden` actions stay rejected (Section 8 unchanged).

## 4. Delivered university report — factual review

Artifacts: `docs/phase07/acceptance/evidence/task-842d176cd93a1fdf/`
(report.pdf 15 pages / 26,539 chars, university_comparison.xlsx 11 KB,
application_roadmap.md 20.6 KB, manifest.json).

- **Universities**: 16 rows, all real German universities: TUM, KIT, Saarland,
  RWTH Aachen, TU Darmstadt, LMU Munich, Stuttgart, Ruhr-Universität Bochum,
  Goethe Frankfurt, Bauhaus Weimar, HPI (Mannheim row), OTH Amberg-Weiden,
  TU Berlin, Freiburg, Bonn, TU Dresden. Coverage meets the "15 suitable
  public universities" request.
- **Sources**: 38 URLs over 22 unique domains; ~16 are official university /
  programme domains (`tum.de`, `kit.edu`, `uni-saarland.de`, `rwth-aachen.de`,
  `tu-darmstadt.de`, `lmu.de`, `uni-stuttgart.de`, `ruhr-uni-bochum.de`,
  `uni-frankfurt.de`, `uni-weimar.de`, `hpi.de`, `oth-aw.de`, `tu-berlin.de`,
  `uni-freiburg.de`, `uni-bonn.de`, `tu-dresden.de`); service providers are
  DAAD, uni-assist, APS China, Expatrio, Fintiba — legitimate, not content
  farms.
- **Honesty labels**: 41 `[unverified]` markers in the PDF; the XLSX marks
  unverified cells. Fits the rule that unverified research is not presented as
  verified.
- **Inaccuracies / open questions**:
  1. Row "Hasso Plattner School (UNI Mannheim)" — HPI is a private institute
     affiliated with the University of Potsdam, and the row itself says
     "tuition-charging professional master". It does not belong in a list of
     public universities. Flag for correction in a future research run.
  2. Row "TU Berlin — M.Sc. Computational Network Engineering (with security
     modules)" — the programme name is unverified against TU Berlin's official
     catalogue; treat as `[unverified]` until checked.
  3. Deadlines and IELTS thresholds vary by year; several cells are marked
     unverified — they must be re-checked on official pages before applying.
  4. Run-level limitation: the report is English (Bengali glyphs were boxes
     before the font work); the Bengali summary lives in the roadmap.

## 5. Expense Management App v2 — functional review

Artifacts: `docs/phase07/acceptance/evidence/task-9efc4c36d7df8a63/`.

- `storage.ts`: JSON-file persistence (`data/expenses.json`), create/read/save,
  unique ids — persistent within the workspace.
- `service.ts`: add, list with date-range filter, category filter, total,
  total-by-category, CSV export with correct quote escaping — matches the
  request (add/list/total/filter/CSV + JSON persistence).
- Verification from the run: 7/7 tests PASS (add, total, category filter, CSV,
  empty list, date range, special-character round-trip); `npx tsc --noEmit`
  exit 0; compiled `dist/` present; `PREVIEW.md` gives run instructions
  (`npm start` → http://localhost:3000).
- Gap: `/workspace/CHANGELOG.md` was requested but is absent; the change
  summary exists only in the final chat reply. Cosmetic.

## 6. Production configuration defect found during review

`SAHAYAK_TASK_RESEARCH_PROXY` had been set while the worker network is
`bridge`; `AgentTaskConfig.enabled` therefore read `False` and every Telegram
file task was rejected before reaching a Sandbox. Removed the variable; live
check confirms `enabled True`, `network bridge`, `timeout 3000.0`, runner
`/app/scripts/railway_sandbox_task_runner.py`.

## 7. Unfinished requirements carried from the previous sprint

From `docs/phase07/REAL_ACCEPTANCE.md` and the register:

1. Live coding follow-up creating project version 2 with version 1 preserved
   — *partially addressed*: `task-9efc4c36d7df8a63` delivered expense-manager
   v2 as a new build; the in-place versioned-project edit flow still has no
   live evidence.
2. Production Telegram command path (`/taskpause` etc.) live proof — still
   pending; natural-language equivalents are implemented and unit-tested.
3. Browser-harness upgrade to 0.1.16 in the worker image (checkpoint rebuild).
4. Bengali font checkpoint rebuild (`docs/phase07/BENGALI_FONT_RUNBOOK.md`) —
   repository/image changes complete, checkpoint not yet rebuilt.
5. Live diagram-design acceptance task — pending.
6. Worker source-verification reliability: in run 5 only a minority of
   official pages fetched cleanly from inside the Sandbox (DNS flakes); the
   browser path works and the guard now mandates DNS retry + batch scripts.

## 8. Focused regression run

See the sprint report for the verbatim result of
`pytest tests/test_api_budget.py tests/test_rolling_budget.py
tests/test_phase06_trial_budget.py tests/test_agent_tasks.py
tests/test_acceptance_runner.py tests/test_context_continuation.py
tests/test_bengali_font_assets.py tests/test_clarifications.py
tests/test_memory_recall.py tests/test_skill_promotion.py` and the full suite.
