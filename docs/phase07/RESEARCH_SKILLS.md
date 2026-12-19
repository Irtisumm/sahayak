# Research skills review — Phase 7A Workstream 4

Date: 2026-12-19
Source reviewed: [K-Dense-AI/scientific-agent-skills](https://github.com/K-Dense-AI/scientific-agent-skills)
Scope: README/index review only. No skills were installed, no repository code
was executed, and no paid search APIs, extra models or external services were
used or enabled.

The repository is MIT-licensed (© 2026 K-Dense Inc.), while individual
`SKILL.md` files may carry different licenses and optional dependencies. Only
short procedural principles were adopted; no skill text or code was copied.

## Selected relevant skills

| Indexed skill | Relevant guidance | Decision for Sahayak |
| --- | --- | --- |
| Citation Management | Track full source URLs, access dates and provenance; never invent citations. | Adopt guidance in evidence persistence and citation rendering. No Zotero/API integration. |
| Literature Review | Plan focused queries, screen sources, report coverage gaps and avoid treating every result as evidence. | Adopt in `plan_queries`, search-result parsing, source screening and partial-result handling. |
| Scientific Critical Thinking | Separate claims from evidence; consider conflicting evidence and uncertainty; do not overstate conclusions. | Adopt in evidence grading, synthesis prompt and explicit gaps. |
| Scientific Writing | Produce evidence-traceable reports with a clear sources section. | Adopt in report rendering and the guaranteed verified-source list. |
| Research Methodology | Bound independent source checks and define the question before collecting sources. | Adopt in `plan_queries`, fetch caps, URL de-duplication and resume skipping. |
| Uncertainty & Units | State limitations and uncertainty instead of implying precision. | Adopt qualitative uncertainty wording only; no `pint`/GUM dependency was added. |
| Scholar Evaluation | Judge source relevance/quality rather than accepting any page. | Partially adopt the existing subject-token relevance guard in `assess_source`; no new scoring model. |
| Market Research Reports | Use structured report sections (findings, sources, gaps). | Adopt report structure only. |

## Deferred or not adopted

- **Paid/API-backed skills** (Exa Search, Parallel Web, BGPT Paper Search,
  Paperclip, Open Notebook, Paper Lookup provider APIs, pyzotero): deferred.
  Sahayak keeps its existing keyless `web_search` tool and an injected fetcher;
  no paid search API or new credential is authorized.
- **Domain-specific clinical, regulatory, omics and laboratory skills**: out of
  scope for the generic research pipeline.
- **Quantitative uncertainty packages** (`pint`, Monte Carlo/GUM tooling and
  scientific Python stacks): not installed; the pipeline uses stdlib only.
- **Skill installation or loading**: not performed. The review was README/index
  only, as required by the master plan's license/dependency review boundary.

## Mapping to `apps/research_pipeline.py`

1. `plan_queries(topic)` — 3–5 focused, de-duplicated queries covering the
   topic plus official/primary-source, requirements and statistics angles.
2. `parse_search_results(text)` — parses the existing `web_search` output
   (`title`, `snippet`, `url`), keeps only entries with a source URL and
   de-duplicates by URL.
3. `fetch_and_assess(url, topic, fetcher)` — validates the URL before fetching,
   calls `apps.research_evidence.assess_source`, and records honest
   `verified` / `blocked` / `empty` / `irrelevant` statuses. Fetch errors become
   `empty`; empty, login/blocked and wrong-subject pages are never verified.
4. `persist_evidence(task_dir, evidence)` — appends JSONL under the task
   directory via the existing evidence store; verified and rejected records are
   kept for provenance.
5. `build_synthesis_messages(topic, verified_evidence)` — lists only verified
   sources with full absolute URLs and access dates, requires explicit
   `Gaps and uncertainties`, forbids fabricated citations and reports excluded
   unverified records.
6. `write_report_artifact(task_dir, markdown)` and
   `run_research_pipeline(...)` — write `research_report.md` atomically. With
   fewer than two verified sources, the synthesizer is not called and an honest
   partial report/result (`status: "partial"`, `partial: true`, explicit
   `partial_reason`) is written. The final report always includes every verified
   source's full URL and access date.

## Guardrails preserved

- Offline tests inject fake search, fetcher and synthesizer callables; tests make
  no network or LLM calls.
- No new dependency, no skill install, no extra model, no paid API and no
  credential were added.
- No unverified page is cited; a partial result is labeled as incomplete rather
  than presented as a completed research report.
