# Sahayak — Technical Backlog

Known limitations and observed defects that are **documented, not fixed**. Nothing
in this file is implemented in the current build. Ordered roughly by user impact.
Recorded 2026-12-13 after the Phase 01B stable checkpoint (owner Telegram
acceptance: 14/16 full, 2 partial).

## BL-1 — General factual hallucination (LLM answers)

- **Observed:** the Dhaka→Chattogram travel answer reported a distance of about
  620 km (incorrect; the road distance is ~250–300 km).
- **Cause:** the model answered a factual question from its own knowledge on the
  LLM path. The deterministic layer only covers clock/date, arithmetic, weather
  and search-backed price questions; general facts are not grounded.
- **Impact:** user-visible incorrect facts. This is the highest-priority
  correctness gap.
- **Not a regression:** pre-dates the time-routing hotfix; unrelated to it.
- **Future direction:** route "distance between X and Y" style questions through a
  grounded tool, and/or add an ungrounded-answer guard. Requires an intelligent
  intent router (see BL-4).

## BL-2 — Compound name-and-time requests can return an LLM-generated wrong time

- **Observed:** a message that asks for a personal fact *and* the time can still
  be answered by the LLM, which may fabricate the time.
- **Current mitigation:** compound messages are deliberately NOT answered by the
  deterministic fast path (`is_compound_request`), and the memory shortcut is
  skipped for them, so nothing is silently truncated. They reach the normal
  pipeline, which owns both halves.
- **Residual risk:** the pipeline's answer is LLM-mediated, so the time half can
  still be wrong. A correct fix needs multi-intent orchestration (answer the
  clock deterministically *and* the memory question deterministically, in one
  reply). Out of scope for the hotfix.

## BL-3 — Other-city time queries return a clarification, not the timezone

- **Observed:** "What time is it in Tokyo?" / "লন্ডনে এখন কয়টা বাজে?" return an
  honest clarification instead of Tokyo/London time.
- **Why:** only `Asia/Dhaka` (the configured zone) is reliably resolvable; no
  city→IANA mapping exists, and substituting the default zone for an explicitly
  requested different place is forbidden. A clarification was chosen over a
  silently wrong answer.
- **Future direction:** a vetted city/alias→IANA resolver (offline table or a
  geocoding lookup), with the default zone never used as a fallback.

## BL-4 — Intent routing is heuristic and regex-based

- **Observed:** intent classification is a set of anchored regular expressions
  plus small detectors.
- **Impact:** coverage-bounded. Unknown phrasings miss the fast path (and can
  reach the LLM), and some phrasing shapes are only handled because of the
  anchor rules. `এখন কয়টা বাজে, বলো?` is treated as compound due to its comma and
  takes the LLM path.
- **Constraint:** the owner directed that the regex must **not** keep expanding.
- **Future direction:** an intelligent intent router (small classifier or
  structured intent model) replacing regex heuristics, with the regex path kept
  as a fast, deterministic fallback.

## BL-5 — Final independent review unavailable

- **Observed:** the final revision (explicit-location clarification + compound
  guard) could **not** be independently reviewed. Four sub-agent dispatches
  failed: 2× account Pass allowance exhausted, 2× provider protocol error
  (`enable_thinking`/`thinking cannot be converted to another protocol`).
- **Mitigation:** the Lead performed the verification and disclosed it. Earlier
  rounds did complete and produced real findings (round 1 NO-GO: four missed
  phrasings, a zero-width-joiner fold bug, and false positives from widening;
  round 2 GO).
- **Impact:** the final revision lacks independent sign-off.

## BL-6 — No exact pre-hotfix rollback point

- **Observed:** the previously deployed build could not be restored exactly. The
  only pre-hotfix artifact (13:39 snapshot patch) predated the Phase 01B review
  fixes and contained no `claim_token` changes; no git stash existed.
- **Mitigation:** the owner explicitly accepted a forward-fix-only deployment;
  a hash-verified snapshot of the *new* candidate was taken before deploying.
- **Policy:** future deployments must satisfy the pre-deployment checklist in
  AGENTS.md (versioned checkpoint + verified previous-build snapshot + manifest +
  fresh DB backup + verified rollback + acceptance tests).

## BL-7 — `taskkill` cannot gracefully stop the runtime

- **Observed:** `taskkill /PID <shim> /T` without `/F` fails on this console app
  ("can only be terminated forcefully"). Forced termination skips `run_lite`'s
  `finally` cleanup, so the PID lock file is left behind.
- **Operational rule:** after any forced stop, delete the stale
  `data/sahayak.lock` before starting (verify the recorded PID is dead first).
