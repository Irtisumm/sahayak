# Phase 02 — Intelligent Permanent Memory (implementation plan)

**Status: PLAN ONLY.** Nothing in this document is implemented. No dependencies
are added, no provider is integrated, and no schema is migrated until the owner
approves this plan.

Goal: make Sahayak remember a person the way a careful assistant does — accurate,
attributable, correctable, forgettable on request, and never a source of
fabrication. Built to run locally first, with cloud providers optional and
replaceable.

## 1. Scope and non-goals

In scope: structured personal facts, multilingual extraction and recall,
episodic + semantic memory, hybrid retrieval, provenance/confidence, the full
correction and forgetting lifecycle, and provider-agnostic memory/embedding
interfaces.

Non-goals (this phase): new infrastructure (no new broker/container/service),
managed-vector-DB lock-in, autonomous self-modification, and any change to the
time/arithmetic/weather tool behaviour delivered in Phase 01B.

## 2. Structured personal facts

Promote the current `user_prefs` key/value store into a typed fact model.

- `Fact`: `id`, `user_id`, `key` (normalized), `value`, `value_type`
  (`text|date|number|place|person|enum`), `confidence`, `source_message_id`,
  `source_text`, `observed_at`, `valid_from`, `valid_to`, `superseded_by`,
  `status` (`active|superseded|forgotten|expired`).
- Keep the existing `forgotten_facts` tombstone (key-only) and the
  `forgotten_before_at` boundary — both are already in production and must keep
  working (backward compatibility).
- Contradiction policy: a new value for a live key supersedes the old row
  (`status=superseded`, `superseded_by` set) rather than overwriting in place, so
  history is auditable and reversible.

## 3. Multilingual extraction and recall

- Extraction stays rule-first for high-precision patterns (as today: name, city,
  arbitrary `X is Y`), extended to Bengali locative/case variants using the
  existing folding helper (`fold_bengali`) so spelling variants normalize.
- Recall must accept Bengali + English paraphrases for the same key. Reuse the
  current session-scoped deterministic recall so common questions answer with no
  model call.
- Rule-first keeps precision and cost low; an optional model-assisted extractor
  (behind the provider interface, off by default) can propose facts with
  `confidence < 1.0` for confirmation.

## 4. Episodic and semantic memory

- **Episodic:** what happened, when — summaries of conversations and significant
  turns, already partly present via `memory_chunks` + `summarize_old_turns`.
- **Semantic:** what is true about the person — the typed facts above.
- Link them: each fact carries `source_message_id`, so any fact can be traced to
  the turn that produced it.

## 5. Hybrid retrieval

- Combine (a) keyword scoring (exists), (b) the typed-fact lookup (exact and
  paraphrase), and (c) optional vector similarity behind a replaceable embedder.
- Rank by a blend of lexical match, semantic similarity, recency, and
  `confidence`. Retrieval must be **deterministic and local** when embeddings are
  disabled — the system must work with zero cloud calls.
- Forget/supersede filters apply to every retrieval path (as in Phase 01B), so a
  forgotten or superseded fact can never re-enter the prompt.

## 6. Provenance and confidence

- Every fact stores its source (`source_message_id`, `source_text`) and a
  `confidence` score.
- Public/user-facing answers should be able to state provenance on request
  ("you told me this on <date>"), and must downgrade or refuse when confidence is
  low rather than assert.

## 7. Correction, forgetting, and lifecycle

- **Correct:** user says a new value → supersede the old, keep history.
- **Forget:** tombstone + boundary (already shipped); extend to facts, chunks
  and summaries uniformly. Never claim complete erasure; report what was done.
- **Expire:** facts with `valid_to` (e.g. "currently in Chittagong until Friday")
  stop being asserted after the window.
- **Lifecycle states** drive retrieval filters: only `active`, non-expired facts
  are asserted.

## 8. Replaceable memory and embedding providers

Interfaces, all with a local default and no vendor lock-in:

- `MemoryStore` (local SQLite default; optional remote implementation).
- `EmbeddingProvider` (local model or hash-based fallback; optional remote).
- `FactExtractor` (rules default; optional model-assisted).

Swapping a provider must not change the interfaces or the stored fact model.

## 9. Local-first operation

- Default runtime: SQLite + local embeddings + rules. No network required for
  memory read/write or recall.
- Cloud providers are opt-in, individually enabled, and governed by a
  configurable cost limit.

## 10. Optional Supabase and Cloudflare evaluation

Evaluation only — not integration, and only after owner approval.

- **Supabase:** candidate for a managed Postgres + optional pgvector store.
  Evaluate latency from the owner's region, free-tier limits, row-level security
  for per-user isolation, and export/exit path.
- **Cloudflare:** candidate for edge retrieval or caching (D1/Vectorize/Workers).
  Evaluate free-tier limits, data residency, and whether it can remain strictly
  optional.
- Decision criteria: free-first, no irreversible lock-in, no secrets in the repo,
  and a documented exit path back to local-only.

## 11. Migration strategy

- Additive Alembic migrations (Postgres) plus the existing SQLite drift path for
  LITE mode; each step must be idempotent and offline-validatable
  (`alembic upgrade <a>:<b> --sql`).
- Backfill the existing `user_prefs` rows into `Fact` without changing current
  behaviour; keep reading both during the transition.
- Every migration ships with a tested down-path or a documented, verified
  rollback; a fresh DB backup is taken before applying.

## 12. Privacy

- Personal data stays local by default; no fact leaves the host unless the owner
  enables a provider.
- Never print or log secret values or raw personal memory in logs.
- Forgetting must be effective across every derived store (facts, chunks,
  summaries, embeddings).

## 13. Testing strategy

- Unit: extraction (multilingual variants, negation/quotes/hypotheticals never
  stored), supersede/relearn, expiry, forgetting across all retrieval paths.
- Property/invariant: a superseded or forgotten value never appears in any
  retrieval output; retrieval is deterministic with embeddings disabled.
- Integration: end-to-end learn → correct → forget → recall through the handler.
- Regression: the Phase 01B deterministic time/arithmetic/weather behaviour must
  remain green (currently 218 tests).
- No fabrication: unknown personal facts are refused, never invented.

## 14. Rollback strategy

- Code: versioned checkpoint (tag) + a verified runnable snapshot of the previous
  build, per the AGENTS.md pre-deployment checklist.
- Data: fresh pre-migration backup + tested restore; migrations additive so the
  previous build can still read the DB.
- If a migration fails: stop, preserve evidence, do not auto-restore, and propose
  a controlled forward fix.

## 15. Suggested sequencing (for later approval)

1. Typed fact model + additive migration + backfill (no behaviour change).
2. Multilingual extraction/recall hardening + tests.
3. Supersede/expire lifecycle + retrieval filters.
4. Provider interfaces + local defaults (no cloud).
5. Optional embeddings + hybrid ranking (local-first).
6. Provider evaluation notes (Supabase/Cloudflare) — owner decision gate.

Estimated effort and exact acceptance tests to be produced per step, each with
its own review and gates. No step begins without owner approval.
