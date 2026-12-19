# Research Partial-Result Recovery Design

Date: 2026-12-19
Scope: Design only (no production code or test changes in this task).
Worktree inspected: `sahayak-phase06`.

## 1. Exact failure boundary in current code

A long Hermes research task already produces a useful result directory on disk
before the app decides to report failure. The break happens in two stages.

### 1.1 Runner side already preserves a failed/partial manifest

`deploy/phase05-acceptance/run_acceptance.py::run_live_task`:

- Runs `hermes chat` with `cfg.timeout` (`~2032-2046`). On
  `subprocess.TimeoutExpired`, it sets `timed_out = True`, records
  `error = "hermes session timed out after ..."`, and parses whatever
  `stream-json` was captured.
- Always attempts `docker cp` of `/workspace` into the task directory after the
  session ends (`~2050-2059`), even after timeout or a non-zero exit.
- Scans the collected files and runs `validate_task` (`~2061-2064`).
- `status = "completed" if (session_ok and ok) else "failed"` (`~2089`).
  The only recovery exception is
  `_turn_limit_deliverable_recovery` (`~944-972`, called at `~2068-2087`),
  which is narrowly limited to Hermes exit 1 at the turn ceiling with valid,
  non-empty deliverables and no concrete error frame.
- `build_manifest` (`~1711-1793`) writes `ok = status in {"completed",
  "dry-run"} and all(c.ok for c in checks)` (`~1780`). For custom tasks it still
  writes `summary` (`~1781`) and the verified `artifacts` list (`~1782-1789`)
  and the full `validation`/`files`/`hermes`/`error` metadata.
- Therefore a timeout, non-turn-limit non-zero exit, or validation failure
  already produces a manifest with `ok=false`, `status="failed"`, verified
  `artifacts` and possibly a partial `summary`.

`deploy/railway/sandbox_checkpoint_task.py::main` (`~243-280`) always builds and
prints the bounded results/skills archive after `run_acceptance.py` exits or
times out (`rc=124`), so the failed manifest/artifacts can be returned from the
Sandbox. One timing risk: its subprocess timeout is `timeout_seconds + 60`
while `run_acceptance.py` may spend up to `COPY_TIMEOUT` (120 s) on `docker cp`;
the wrapper can kill the runner before the final manifest is written. Periodic
checkpoints (section 4) close that gap.

`scripts/railway_sandbox_task_runner.py::main` (`~353-410`) parses the archive
even when the inner return code is non-zero, extracts it, and runs
`_rewrite_manifest` (`~160-200`, called at `~387-392`). It then returns the
non-zero inner status (`~407-409`). So the host result directory usually
already contains the rewritten partial manifest and verified local artifact
paths.

### 1.2 App side discards the manifest because of the exit-code gate

`apps/agent_tasks.py`:

- `_run_subprocess` raises `AgentTaskTimeout` after killing the process tree on
  timeout (`~618-620`) and raises
  `AgentTaskError("acceptance runner exited with status ...")` whenever
  `process.returncode != 0` (`~627-628`).
- `_run_agent_task_locked` catches `AgentTaskTimeout` (`~469-471`) and enqueues
  `_TIMEOUT_REPLY`; it catches any other `Exception` (`~474-477`) and enqueues
  `_FAILURE_REPLY`. Neither path reads `manifest.json`.
- Even if the manifest is read, `if not manifest.ok:` (`~407-410`) sends
  `_FAILURE_REPLY` and returns before any summary or document delivery.
- `RunnerManifest` (`~79-85`) only models `ok`, `summary`, `artifacts`,
  `spend`. Extra fields such as the runner's existing `status` are ignored by
  Pydantic defaults. `_read_manifest` (`~692-707`) verifies every artifact path,
  size and SHA-256 before returning.
- Progress notices are already durable (`_send_progress_updates`, `~480-507`,
  dedupe keys `agent-task:{slug}:progress:{n}`). The failure reply is a separate
  `agent-task:{slug}:failure` row. No artifact row is ever written for a failed
  task.

This is the exact failure boundary: the runner has already collected and
checksummed useful files and written an `ok=false` manifest, but
`apps/agent_tasks.py::_run_subprocess` turns the runner's non-zero exit (or
timeout) into an exception before `_read_manifest` is called, and the
`manifest.ok` gate would reject it even if it were read.

## 2. Manifest validation and preserving partial without claiming success

- Validation is strict on artifacts: absolute path, regular file, exact size,
  exact SHA-256 (`_read_manifest`). The runner's `_rewrite_manifest` repeats the
  size/SHA-256 check while rewriting Sandbox paths to host paths.
- The manifest is JSON with schema `sahayak.acceptance.task.v1`; custom-task
  consumers require top-level `ok`, `summary`, `artifacts`, `spend`.
- `core/cloud/task_archive.py::_parse_local_manifest` also requires `ok` bool,
  `summary` str, `spend` object and `artifacts` list; it accepts `ok=false` and
  ignores extra fields. If partial metadata must survive an R2 restore, that
  module would need optional fields added; it is not required for Telegram
  delivery.

A partial manifest can be preserved honestly by keeping `ok=false` and adding
explicit, opt-in partial fields. Old manifests (`ok=false` without partial
fields) remain non-deliverable failures, so no existing task starts being
reported as successful.

## 3. Proposed partial-result contract

### 3.1 Manifest fields (all additive, backward compatible)

```json
{
  "ok": false,
  "status": "partial",
  "partial": true,
  "partial_reason": "timeout",
  "partial_reason_detail": "hermes session timed out after 900s",
  "summary": "<model text or deterministic partial summary>",
  "artifacts": [
    {"path": "/abs/host/path/research_report.md", "size": 1234, "sha256": "..."}
  ],
  "sources": [
    {"url": "https://example.org/report", "verified": true, "origin": "tool_result"}
  ],
  "validation": {"ok": false, "checks": []},
  "error": "hermes session timed out after 900s",
  "spend": {}
}
```

Field semantics:

- `ok`: strictly means "fully completed and every validation check passed".
  Partial results MUST keep `ok=false`. Never use `ok=true` for partial output.
- `status`: `"completed"`, `"failed"`, `"partial"`, or `"dry-run"`.
  `"partial"` is a distinct terminal outcome, not a success.
- `partial`: boolean; `true` only when a verified useful subset exists.
- `partial_reason`: bounded machine-readable enum, e.g. `timeout`,
  `hermes_nonzero_exit`, `turn_limit_validation_failed`,
  `interrupted`, `validation_incomplete`. Never put raw stdout/stderr, tokens
  or stack traces in it.
- `partial_reason_detail`: optional short, secret-redacted human detail, bounded
  length (same redaction already used by `_session_artifacts`).
- `summary`: may be the model's partial final text, but delivery MUST wrap it
  with explicit incomplete wording. If empty/untrustworthy, use a deterministic
  partial summary naming the verified files.
- `artifacts`: same schema as today. Only regular files that pass path, size and
  SHA-256 checks; no session/evidence/manifest internals and no empty files
  should be offered for partial delivery.
- `sources`: optional list derived from actual observed session tool traffic
  (section 5). Used for source-attribution gating and honest wording.
- `spend`: unchanged; partial delivery must not trigger another model run.

### 3.2 Delivery gate in `apps/agent_tasks.py`

Deliver partial results only when ALL of these hold:

1. `manifest.ok is False`
2. `manifest.status == "partial"` and `manifest.partial is True`
3. `manifest.partial_reason` is present and is a known bounded reason
4. At least one verified artifact is deliverable (after
   `_telegram_delivery_artifacts` filtering), or a non-empty summary passes the
   source-attribution gate
5. The manifest and artifacts pass existing path/size/SHA-256 validation
6. For research-like results, source-attribution checks pass (section 5)

If any condition fails, fall back to the current failure/timeout notice.

### 3.3 Telegram delivery behavior

- Do not send the generic `_FAILURE_REPLY`/`_TIMEOUT_REPLY` together with the
  partial payload. Send one honest partial summary message that states the task
  did not complete and why.
- Bengali partial summary template (never "সম্পন্ন"):
  - `কাজটি সম্পূর্ণ শেষ হয়নি (কারণ: ...)। এর মধ্যে যাচাই করা আংশিক ফলাফল নিচে পাঠানো হলো।`
  - Follow with the partial summary text (bounded) and the verified source URLs
    if any.
- Document captions must be clearly partial:
  - `আংশিক ফাইল (কাজ সম্পূর্ণ হয়নি): <filename>`
- Dedupe keys must be stable and distinct from full-success keys:
  - partial summary: `agent-task:{slug}:partial:summary`
  - partial documents: `agent-task:{slug}:partial:artifact:{index}`
  - keep `agent-task:{slug}:ack` and progress keys unchanged.
- Do not run autonomous website publishing for partial results; keep
  `website_publishing.publish_task_site` gated behind `manifest.ok` (currently
  it is only called after the `ok` check). R2 archival may remain non-gating,
  but partial metadata is optional there.
- Never include raw error details, token values, session logs or unverified
  URLs in Telegram text.

## 4. Incremental / durable checkpoints with minimal architecture change

Keep the existing runner/Sandbox/manifest architecture. Add checkpoints inside
`run_acceptance.py` and export them through the existing archive path.

1. **Periodic atomic checkpoint during a custom live run.**
   In `run_live_task`, while the `hermes chat` subprocess is running, use a
   bounded timer/background loop (or `Popen` + poll) to periodically run the
   existing `docker cp` collection into the task directory, scan files, and
   atomically write a partial manifest (`ok=false`, `status="partial"`,
   `partial=true`, `partial_reason="running"` or similar) via a temporary file
   in the parent directory followed by `os.replace`. Keep the interval bounded
   (for example 30-60 s, capped count) and do not change model/API limits.
2. **Finalize on every exit path.**
   On timeout, non-zero exit, auth failure or copy failure, write the final
   partial/failed manifest before container removal whenever at least one
   verified non-empty file or validated summary exists. Preserve the existing
   turn-limit recovery behavior (`status="completed"` only for that narrow
   case).
3. **Avoid polluting artifact scans.**
   Write temporary manifest files outside the task directory (same filesystem)
   and replace `manifest.json` atomically. Do not create temp files inside the
   task directory that `scan_collected_files` would include as artifacts.
4. **Sandbox wrapper tolerance.**
   `sandbox_checkpoint_task.py` already archives `RESULTS_DIR` on normal and
   timeout exits. Ensure a timed-out `run_acceptance.py` is given a brief
   graceful termination window before being killed so its last checkpoint is
   flushed, and continue archiving even when `rc != 0`.
5. **Host extraction.**
   `scripts/railway_sandbox_task_runner.py::_rewrite_manifest` preserves
   unknown JSON fields automatically, so partial fields pass through. Keep its
   existing strict artifact path/size/SHA-256 verification.

Limitation: checkpoints are durable on the Sandbox filesystem and are returned
whenever the wrapper exits or times out normally. A hard Sandbox VM crash before
the wrapper archives still loses unexported data; fixing that would require
streaming to external storage and is out of scope for this minimal design.

## 5. Source attribution and "no fabricated sources"

Current enforcement is mostly prompt-level:

- `execution_prompt` (`run_acceptance.py` `~704-705`) tells Hermes to use real
  external sources and not invent facts.
- `apps/hermes_integration.py::_build_messages` (`~486-491`) and the routing
  prompts require real retrieved sources and real URLs.
- `core/tools/builtin.py::_source_suffix` attaches resolved URLs to
  `web_search` results.
- Catalog task 2 validation checks at least two URLs in `research_report.md`
  (`run_acceptance.py` `~1248-1255`), but custom tasks have no source check.

Minimal generic enforcement for partial results:

1. **Record observed sources from the session, without new network calls.**
   Add a helper in `run_acceptance.py` that extracts normalized absolute
   `http(s)://` URLs from `parsed["tool_use"]` inputs and
   `parsed["tool_result"]` payloads (the raw frames are already retained by
   `parse_stream`). Bound count and URL length, deduplicate, and write them to
   `manifest["sources"]` with `verified: true` / `origin`. This is evidence of
   what was actually observed in the session, not a network re-fetch.
2. **Validate research citations.**
   In `validate_task` for custom tasks, when the prompt asks for research /
   sources / report (using the existing research markers), require at least one
   full `https?://` URL in the summary or research artifact and require every
   URL cited there to be present in `manifest["sources"]`. Add a deterministic
   check name such as `custom:source_attribution`. For all tasks, flag any cited
   URL not observed in the session.
3. **Gate partial delivery on attribution.**
   For research-like partial results, do not present unobserved URLs as
   sources. If a partial summary or artifact cites URLs absent from the observed
   set, either withhold that research artifact/partial and send an honest
   notice, or deliver only a clearly labelled partial summary listing only
   observed URLs. The safest default is to withhold the research artifact and
   say sources could not be verified. If no observed source exists, explicitly
   say so rather than fabricating or echoing model-invented URLs.
4. **Deterministic partial summary.**
   Prefer a runner-generated summary naming verified artifacts and only
   observed source URLs (similar to `_deliverable_summary`) over trusting an
   arbitrary model summary for a failed run.

## 6. Retry / resume strategy

Current duplicate controls:

- `apps/agent_tasks.py::_task_slug` hashes chat id + prompt + one-minute bucket;
  `_TASK_LOCKS` serializes the same slug in-process; `_task_ack_exists` checks a
  durable `agent-task:{slug}:ack` outbox row.
- `scripts/railway_sandbox_task_runner.py` uses a results-dir file lock
  (`.railway-sandbox.lock`) via `RailwaySandboxRunner`; one active Sandbox
  session per lock.
- The bridge rolling ledger is the final authority on request limits; there is
  no automatic retry loop in `agent_tasks.py`.

Recommended strategy:

- **No automatic retry in this change.** A failed/timeout task that produced
  verified partial output is terminal: deliver the partial result once and stop.
  This guarantees no duplicate execution and no additional API usage.
- **If explicit resume is added later:**
  - Require an explicit owner request / command, not an automatic retry.
  - Reuse the original task identity/slug and checkpoint directory; acquire the
    same per-slug lock and durable claim before launching.
  - Check the existing manifest/artifacts first: if a complete result already
    exists, deliver/return it instead of rerunning Hermes.
  - Before launching, read the rolling ledger and refuse if remaining request
    headroom is insufficient; never increase caps or bypass the ledger.
  - Cap resume attempts (for example one) and persist attempt state in the task
    directory. Use attempt-scoped outbox dedupe keys
    (`agent-task:{slug}:attempt:{n}:...`) so already-sent partial messages/files
    are not resent, while a later complete result can still be delivered.
  - Keep partial keys distinct from complete keys so a resume that succeeds does
    not collide with an earlier partial delivery.
- The existing ack/outbox dedupe and Sandbox lock prevent concurrent duplicate
  runs; resume must go through those same controls rather than starting a second
  independent runner.

## 7. Minimal code path changes (files/functions only)

No production edits are made in this task. The minimal implementation surface
would be:

1. `deploy/phase05-acceptance/run_acceptance.py`
   - `build_manifest`: add optional `partial`, `partial_reason`,
     `partial_reason_detail`, `sources`, and set `status="partial"` while
     keeping `ok=false`.
   - `run_live_task`: classify timeout/non-zero/validation-incomplete runs with
     verified output as partial; add periodic atomic checkpoint collection and
     final manifest write on all exit paths; preserve narrow turn-limit
     `completed` recovery.
   - New helpers near `_turn_limit_deliverable_recovery`:
     `_observed_source_urls(parsed)`, `_partial_summary(task, files, ...)`,
     `_write_checkpoint_manifest(...)` (atomic).
   - `validate_task`: add generic custom research source-attribution checks.
2. `deploy/railway/sandbox_checkpoint_task.py`
   - `main`: ensure timeout path gives `run_acceptance.py` a brief graceful
     termination window and always archives `RESULTS_DIR` (already does on
     normal/non-zero; verify timeout path).
3. `scripts/railway_sandbox_task_runner.py`
   - No mandatory change for field pass-through (`_rewrite_manifest` preserves
     extra JSON fields). Update `DEFAULT_CHECKPOINT` only when a new checkpoint
     is approved/deployed; `_parse_archive`/nonzero extraction behavior stays.
4. `apps/agent_tasks.py`
   - `RunnerManifest`: add optional `status`, `partial`, `partial_reason`,
     `partial_reason_detail`, `error`, `sources` with backward-compatible
     defaults.
   - `_run_agent_task_locked`: on `AgentTaskTimeout`, `AgentTaskError` and
     `not manifest.ok`, attempt a guarded partial read/delivery before falling
     back to the existing failure/timeout replies.
   - New `_partial_delivery_payloads(...)` / `_deliver_partial_if_available(...)`
     helpers; reuse `_telegram_delivery_artifacts` and `_read_manifest`.
   - Keep `website_publishing` gated to full `ok=true`; keep R2 archival
     non-gating.
5. No change required for minimal recovery in:
   - `apps/worker/handlers.py` (routing/progress flow unchanged)
   - `apps/task_routing.py`, `apps/hermes_integration.py` (routing and source
     prompts already in place)
   - `core/tools/builtin.py` (web_search already exposes source URLs)
   - `apps/website_publishing.py` (stays gated on full success)
6. Optional only if partial metadata must survive R2 restore:
   `core/cloud/task_archive.py` manifest encode/decode helpers.

## 8. Test strategy (offline only)

No network, real model, Docker, Railway, credentials or production access.

- `tests/test_acceptance_runner.py` / `tests/test_phase06_deliverable_recovery.py`
  - Timeout/non-zero exit with a verified non-empty artifact produces
    `status="partial"`, `ok=false`, `partial=true`, expected
    `partial_reason`, verified artifact entry, and an honest deterministic
    summary.
  - Existing turn-limit `completed` recovery and genuine error-frame failures
    remain unchanged (regression).
  - Missing/empty/invalid artifact does not produce partial success.
  - Observed-source extraction includes URLs from tool frames; a cited
    unobserved URL fails source-attribution validation.
  - Atomic checkpoint manifest is readable during/after interruption and does
    not appear as an artifact.
- `tests/test_agent_tasks.py`
  - Non-zero runner exit plus partial manifest delivers one partial summary and
    verified documents with partial captions and partial dedupe keys; no generic
    failure duplicate, no "সম্পন্ন" wording, no `ok=true`.
  - Timeout plus partial manifest delivers partial; timeout without manifest
    keeps existing timeout notice.
  - `ok=false` without `partial=true` keeps existing failure behavior
    (backward compatibility).
  - Unverified/missing artifact or source-attribution failure falls back to
    honest failure/withholds research artifact.
  - Secrets/tokens never appear in logs or outbox payloads; website publishing
    is not invoked for partial results.
- `tests/test_phase06_sandbox_task_runner.py`
  - `_rewrite_manifest` preserves partial fields while rewriting artifact paths.
  - Non-zero inner return with archive still extracts and rewrites a partial
    manifest.
- New/extended tests for `deploy/railway/sandbox_checkpoint_task.py` (offline
  subprocess fake) verifying timeout/non-zero still archives results and any
  existing checkpoint manifest.

## 9. Deployment implications (checkpoint update required)

- `run_acceptance.py` and `sandbox_checkpoint_task.py` are baked into the
  verified Railway checkpoint (`sahaya-hermes-worker-v5`), executed as
  `/opt/sahayak/run_acceptance.py` and
  `/opt/sahayak/sandbox_checkpoint_task.py`. Updating the app image alone will
  NOT change Sandbox behavior.
- A new checkpoint (for example `sahaya-hermes-worker-v6`) containing the
  updated runner/wrapper is required. Checkpoint creation/verification is an
  owner-approved Railway action; keep v5 for rollback.
- Deployment order:
  1. Implement and verify offline tests.
  2. Build/verify checkpoint v6 with the updated baked files.
  3. Deploy app changes (`apps/agent_tasks.py`) and set
     `SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v6` (and update
     `DEFAULT_CHECKPOINT` if desired) after owner approval.
  4. Verify no active Sandboxes remain; confirm one replica/poller and healthy
     service state.
- Compatibility is safe in both mixed states:
  - New app + old v5 checkpoint: v5 manifests lack `partial=true`, so the app
    continues to send the existing failure notice.
  - Old app + new v6 checkpoint: old app still raises on non-zero exit / rejects
    `ok=false`, so no partial is delivered, but behavior is no worse than today.
- No architecture redesign, no API limit increase, no credential/ledger changes,
  and no commit/push/deploy is part of this design.
