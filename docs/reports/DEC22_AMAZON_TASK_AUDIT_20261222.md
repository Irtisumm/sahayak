# Audit — Amazon Wholesale task chain, 22 Dec 2026 21:15–21:34 MYT

Production evidence only (no task re-run). Deployment `cb82f313` (commit `53ebc01`).
Both attempts were executed by the new context-aware pipeline deployed at 21:01 MYT.

## 1 · The two attempts

| | Attempt 1 | Attempt 2 (auto-continuation) |
|---|---|---|
| Task | `task-da0c30d02c4b6581` | `task-5fb700cedfd4dbd4` (`resumed_from` attempt 1) |
| Window (UTC) | 13:15:27 → 13:27:37 (12 m 10 s) | 13:27:37 → 13:33:50 (6 m 12 s) |
| DB status | `failed`, partial | `failed`, partial |
| Worker exit | 1 — result frame: "This conversation (including attachments) has grown too large … Session auto-reset" | **0, no error** |
| Timeout / auth | `timed_out=false`, `auth_rc=0` | `timed_out=false`, `auth_rc=0` |
| Requests (Hermes) | 47 `requests_upper` | 30 `requests_upper` |
| Tokens (Hermes frames) | 1,446,625 in / 43,202 out | 845,284 in / 19,173 out |
| Delivered to owner | `amazon_wholesale_business_workbook.xlsx` (16,292 B) | `amazon_wholesale_90day_action_plan.md` (13,488 B) + `amazon_wholesale_business_report.pdf` (55,742 B) |
| Inherited workbook | — | present, unchanged, **not re-delivered** |

Attempt 1 failed on the **context window** (not timeout, not provider failure). It had
already written and verified the workbook (OOXML + formula checks passed); the PDF
was still missing (`custom:requested_pdf` false), so partial delivery + one bounded
continuation was the intended path. Attempt 2 finished cleanly and produced the PDF
and the 90-day plan while reusing the inherited workbook.

## 2 · Why attempt 2 was reported incomplete

Manifest validation of attempt 2 (all checks):

| Check | Result |
|---|---|
| `custom:artifacts` 3/3 non-empty | ok |
| `custom:requested_pdf`, `custom:requested_xlsx` | ok |
| `custom:seed_updated:amazon_wholesale_business_workbook.xlsx` | **FAIL — "deliverable is unchanged from the seed"** |
| PDF header / eof / page, XLSX OOXML + formulas | ok |
| `validation:all` | false (because of the single check above) |

`custom:seed_updated:<file>` is produced by the runner for any seeded deliverable
that is byte-identical in the output. That check is right for an owner follow-up
that asks to *modify* a seeded deliverable. For an **automatic continuation** the
seed is the parent attempt's already-delivered, verified work and the resume
contract explicitly says to reuse it unchanged — so the check contradicted the
continuation contract and turned a completed deliverable set into "failed/partial"
(`কাজটি সম্পূর্ণ হয়নি…` sent to the owner for both attempts).

The continuation manifest did correctly recognise the previously delivered file in
two places: `_new_artifacts_only` filtered the inherited workbook out of Telegram
delivery (owner received it once), and `state.completed_outputs` listed all three
files. Only the seed_updated check mis-classified the unchanged inherited file.

## 3 · General correction implemented (`apps/agent_tasks.py`)

- `_deliverables_validated(manifest, ignore=…)` — validation checks expected to fail
  for the attempt can be ignored.
- `_inherited_seed_exemptions(manifest, inherited_artifacts)` — a failed
  `custom:seed_updated:<file>` is exempted **only** when the unchanged file matches
  an item of this attempt's inherited inventory by name **and size and sha256**.
  A seeded deliverable that was not inherited (or any changed/other file) keeps
  failing.
- Recovery rule in the `not manifest.ok` branch: the task completes only when every
  remaining meaningful check passed **and** either the session hit the context
  window, or (there are inherited exemptions and) the worker session itself ended
  cleanly (exit 0, no error). A missing requested deliverable, a non-inherited
  seed_updated failure, or a genuine nonzero-exit error still stays failed/partial.
- On completion the summary carries an explicit note: the previously delivered file
  was reused unchanged (named) and the remaining files were produced and validated
  in this attempt.

Tests (`tests/test_continuation_inherited_classification.py`, 5): exemption matching
(name+size+sha), non-inherited/different-sha not exempt, end-to-end continuation
completes with only new artifacts delivered and the honest note, missing requested
deliverable still fails, genuine worker error (exit 1, no context markers) still
fails. Targeted regression: 103 passed. Also updated the Dockerfile allowlist test
to permit the previously added `sahayak_workbook.py` runtime script.

## 4 · Deliverable quality (cumulative, as delivered)

- **Workbook** (7 sheets: Category Comparison, Startup Costs, Scenario $3,000,
  Scenario $5,000, Scenario $10,000, ROI Calculator, Comparison; 20 formulas).
  All three requested budget scenarios are present. **Quality defects found:**
  scenario amounts are stored as text (`"$200"`, `"6.7%"`), so `=SUM(B3:B10)`
  sums text cells and excludes rows 11–12, and `=B11-B12` subtracts text —
  the scenario totals do not compute correctly in Excel; the ROI Calculator
  formulas reference wrong cells (e.g. `=ROUND(D1*D2/100,2)`, `=D4+D5+D6` on text
  cells) and one cell contains invalid formula text (`=Price × Referral Rate`).
  They passed the runner's structural formula check (balanced, no self-reference);
  the check does not evaluate calculation semantics.
- **PDF** — 14 pages, 55,742 B, Noto Sans Bengali embedded; rendered pages 1 and 3
  were visually inspected: Bengali shaping is correct (conjuncts, marks), headings
  and `[অনিশ্চিত]` markers render properly, sources listed on the cover. The
  machine-readable text layer is garbled for Bengali (broken ToUnicode after
  shaping) — copy/search on Bengali text is unreliable. Page density is low
  (several pages mostly empty).
- **90-day plan** — 248 lines / 13.2 KB, week-by-week tasks per partner, includes
  the three budgets; English headings with a Bengali title; no unverified markers
  or source URLs in this file.
- **Research** — `sources.jsonl` holds 2 verified sources (sell.amazon.com/fba and
  Wikipedia FBA; written as one JSON object rather than one line per source, so
  `sources_count` reports 1). `research_data.json` lists 8 fetch attempts, most
  blocked (403/404/IncompleteRead). Unverified figures are labelled `[Unverified]`
  / `[অনিশ্চিত]` in the report and workbook notes. Research depth is thin
  (two partially fetched sources; no US supplier, LLC-cost or category-demand
  primary sources).
- Conclusion: the **deliverable contract** is complete cumulatively (workbook +
  Bengali PDF report + 90-day plan), and the worker disclosed uncertainty — but
  the workbook formulas are functionally incorrect and the research base is
  limited. The classification fix does not claim otherwise; a substantive content
  repair (e.g. regenerating the workbook through the deterministic generator from
  corrected data) would be a separate task.

## 5 · Usage and cost for the chain (bridge ledger, 13:15:27–13:34:30 UTC)

- 66 model requests; 2,432,828 input tokens; 66,643 output tokens; **$0.081648**.
- Rolling 24 h ledger after the audit: 434 / 2,000 requests, 13,145,788 / 30,000,000
  input, 441,058 / 1,500,000 output, $0.45171 / $2.00 — limits unchanged.

## 6 · Retention

Historical task rows and messages were not altered (evidence preserved). The fix
applies to future continuations. No production deployment of this fix has been
performed yet — awaiting owner authorization.
