# Release readiness — Sahayak candidate (RC2, 2026-12-15)

Candidate: `sahayak-phase02` @ `0f6a2c6` (worktree, uncommitted by owner constraint).
Snapshot: `%TEMP%` hash-verified, 56 files, 0 mismatches (script: `hermes-dev/snapshot.py`).

## Gates

| Gate | Status |
|---|---|
| Full regression | **437 passed, 0 failed, 0 xfailed** — D1/D2/D3 integrity gates genuinely passing (weekday-allowlist test fixed 2026-12-15) |
| Lint / types | ruff clean, mypy clean (128 files) |
| Memory integrity | D1 corroborated identity (value + concept relation + provenance; None refuses; descriptor/attribute hardening); D2 structured→legacy mirror (timestamp-guarded gap-fill, legacy-value cleaning); D3 ack gate reads back from stores **with value verification**, honest Bengali notice on failure |
| Cloud execution | Hermes (bundled plugin, safe-mode compatible) → Sahayak bridge → Token Harbor `qwen3.7-flash`; budget ledger with cross-process file lock + re-read inside it, epoch expiry, activation marker (deletion fails closed), exhausted-flag persistence, post-call usage reconciliation incl. tools schema |
| Isolated execution | `hermes-worker:zk4417` (digest-pinned `python:3.14-slim@sha256:03d49e…`), non-root, read-only rootfs, resource-capped; **genuine autonomous skill selection proven inside (ZK-4417 evidence)** |
| Network isolation | `hermes-internal` + dual-homed authenticated proxy v2 (WORKER/UPSTREAM token split, internal-only bind, post-decode traversal rejection); **24/24 canaries** on the certified stack; NAT caveat resolved (proxy pinned to internal interface; worker has zero direct egress) |
| MCP | `core/tools/mcp_server.py`: policy.py authoritative at call time (dynamically resolved, flip-aware), `run_code` never exposed, fail-closed denials; contract split proven by tests (build-time → structured JSON; post-build flip → non-execution + `run_sandboxed` denial string — unification deferred); SDK installed in candidate + Hermes venvs |
| Automation | Hermes cron `--no-agent --script` lifecycle verified: create, run, dedupe, failure incident, pause/resume, durable persistence across processes; egress prevention verified with controls (`HERMES_DISABLE_LAZY_INSTALLS=1` + `allow_lazy_installs: false`; skip marker + control run proving the guards cause the suppression) |
| Backup / rollback | **REHEARSED** — pg_dump (50,394 B, sha256 recorded) restored into a throwaway pgvector container; forward migration 0003→0009 verified (30 tables); rollback drill reproduced the pre-migration fingerprint; restart durability ×2; critical finding: `pg_restore --clean` fails over a migrated DB (FKs) — clean-target restore mandated. Authoritative procedure: `docs/ROLLBACK_RUNBOOK.md` (legacy docs marked superseded) |
| Independent review | Two rounds of adversarial review (Explore agent + specialists); all actionable findings integrated; remaining findings documented as deferred |

## Deferred (documented, not blocking)

- Post-build MCP policy flip returns the `run_sandboxed` denial string rather than structured JSON — **non-execution guaranteed on both paths**; return-contract unification deferred.
- App-native scheduler unimplemented (Roadmap Phase 7+); automation surface is Hermes cron via the gateway.
- `memory_readonly.py` / MCP adapter are external-agent interfaces; wiring them into the Telegram runtime path is a design decision for the owner.

## Before any deployment (owner decisions)

1. Fresh inference authorization for skills lifecycle A–E: **20 requests / 350,000 input / 12,000 output / $0.012 ceiling / 60 min** on `qwen3.7-flash` (measured in-container usage ≈ 29k input/turn, 3× host-side; est. actual ≈ $0.0117). The lifecycle runner script is ready (`hermes-dev/skill-demo/lifecycle/run_lifecycle.py`, offline-verified 80/80).
2. Hard network egress block for the worker: internal-network + proxy stack is built and certified; a fully air-gapped variant (`--network none`) loses bridge reachability — pick the trade-off.
3. Reconcile the two legacy rollback documents — DONE (superseded pointers in place; runbook authoritative). Restore rehearsal on PostgreSQL executed; SQLite path rehearsed earlier.
4. Commit/tag the candidate on approval.

## Known limitations

- Home-dir skills invisible under safe mode (structural — tool-registration gate); skill sessions run in the isolated container without safe mode (owner-approved restricted environment).
- `_STORAGE_ACK_RE` is a narrow phrase heuristic (the ack gate reads back from stores, so impact is low); phrase outside the pattern bypasses replacement, not storage integrity.
- In-container requests are ~29k input tokens (skills index + tool schemas + AGENTS.md) vs ~10.7k host-side — size cloud budgets accordingly.
- Worker container egress via default-bridge NAT unless the internal-network+proxy stack is used for that container.
