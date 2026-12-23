# Production deployment instructions + Telegram live acceptance checklist

**Status**: prepared for the release candidate. Deployment itself requires
separate owner approval — nothing here has been executed against production.

## Preconditions (all verified this sprint)

- Candidate: `sahayak-phase02` worktree @ `0f6a2c6` + integration changes
  (437 tests passing; see `docs/RELEASE_READINESS.md`).
- Ledger/bridge: `benchmarks/hermes/sprint_budget_v4.json` preserved as audit
  evidence; any production inference uses a fresh authorization ledger.
- Secrets: provider keys only in `benchmarks/cloud/.env.bench` (git-ignored,
  ACL-restricted) and the production secret store — never in argv, logs, or
  the repo.

## Deployment procedure (exact commands, on owner approval)

1. **Commit the candidate** (owner-approved message), then tag
   `sahayak-v2-phase02-rc1` at the integration commit.
2. **Backup production** per `docs/ROLLBACK_RUNBOOK.md` §1 (pg_dump + SQLite
   online-backup, integrity-verified, stored under `backups/` with a manifest).
3. **Stop the live bot cleanly**: verify PID/lock (`run_lite_live_v5.log`,
   lock 6456), then stop via the normal shutdown path — never kill -9 first.
4. **Deploy the worktree build**: sync the candidate tree to the production
   layout (same layout as the current shim: 13560 → child), preserving
   `.env`, `docker-compose.yml` (kept dirty by design), and the data files.
5. **Apply migrations**: alembic 0010/0011 (task_awaiting_input_status,
   capability_registry) — rehearsed on a prod copy; rollback = restore the
   pre-deploy backup per `docs/ROLLBACK_RUNBOOK.md` (manual, owner-instructed only).
6. **Start the runtime** and verify: PID file + lock created, log
   `run_lite_live_v6.log` (or the owner's preferred name), health probe,
   `auth.rejected` audit working.
7. **Smoke (no cloud)**: local deterministic tools + memory recall on prod data
   (read-only), no cloud inference until the Telegram acceptance passes.

## Telegram live acceptance checklist (execute in order)

| # | Check | Expected |
|---|---|---|
| 1 | Owner sends "What is 6*7?" | `[calculator] ফলাফল: 42` (deterministic tool) |
| 2 | Owner sends "What time is it?" | Bengali clock reply with Asia/Dhaka time |
| 3 | Owner sends "My observatory is Vela-101" | stored in BOTH layers; ack only after durable commit (D3 gate) |
| 4 | Owner sends "What is my observatory?" | `Vela-101` recalled (structured or legacy) |
| 5 | Non-owner sends any message | no reply; `auth.rejected` audit +1 |
| 6 | Duplicate the same message id | processed once (idempotent) |
| 7 | Force a commit failure (test hook) | honest Bengali failure notice, nothing stored |
| 8 | Restart the runtime | previously learned facts still recalled |
| 9 | Cloud turn (separate authorization) | real qwen3.7-flash reply via the bridge, ledger consumption recorded |
| 10 | Rollback drill (owner-instructed) | pre-deploy backup restored; verification per runbook §4 |

## Rollback

Restore the pre-deploy backup per `docs/ROLLBACK_RUNBOOK.md` — manual,
owner-instructed only. Phase 02-only rows become invisible to Phase 01B code
(documented; not lost).

## Known limitations at RC1

- Home-dir skills invisible under safe mode (structural; skill sessions run in
  the isolated container where safe mode is off by owner approval).
- Post-build MCP policy flip returns the `run_sandboxed` denial string
  (non-execution guaranteed; structured-JSON unification deferred).
- Worker container egress via default-bridge NAT unless the
  internal-network+proxy stack is used (built and certified; adoption is an
  owner decision).
- App-native scheduler unimplemented (Roadmap Phase 7+); automation surface is
  Hermes cron via the gateway.
