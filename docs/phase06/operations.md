# Phase 06 — 24/7 Lite runtime connectivity, recovery, and supervision

## Status

**Implemented and verified offline in the Phase 6 worktree only.** No production
host was touched, no service was deployed/restarted, no real Telegram/Ollama/R2
call was made, and no credential was read or written. The runtime remains the
single-process LITE stack already accepted in Phase 5/6:

- SQLite (`data/sahayak.db`) + `InlineQueue` + Telegram **polling** (no webhook,
  no public inbound listener, no public ports).
- Claim-based outbox (`core/gateway/outbox.py`) and event lease tokens.
- Durable scheduler (`core/scheduler/engine.py`), journaling each occurrence as
  a `tasks` row keyed by `schedule:<schedule-id>:<due-time>`.
- Optional R2 artifact recovery is still disabled by default; local files and
  the outbox remain the sole active Telegram delivery path.

No database migration, no new broker/container/service dependency, no scheduler
engine change, and no credential in repository files or status output.

## Files and responsibilities

| Path | Purpose |
|---|---|
| `apps/run_lite.py` | Single-instance lock (POSIX `flock`), startup claim reset hook, component supervision, graceful SIGTERM/SIGINT shutdown, atomic runtime status file, optional `sd_notify` watchdog |
| `core/gateway/outbox.py` | Conditional claim-based dispatch, startup abandoned-claim recovery, expired/NULL lease recovery, per-row lease renewal, NULL `next_try_at` recovery |
| `scripts/cloud_ops.py` | Existing backup/rehearsal/monitor plus read-only `status` JSON and optional heartbeat check in `monitor` |
| `deploy/cloud/operations/sahayak-monitor.service` | Five-minute monitor timer now also checks runtime heartbeat freshness |
| `deploy/cloud/operations/sahayak-lite.service.d/watchdog.conf` | Systemd drop-in enabling `WatchdogSec=120` / `NotifyAccess=main` for the runtime unit |
| `tests/test_phase06_recovery.py`, `tests/test_phase06_recovery_ops.py` | Offline fake-transport/disposable-SQLite tests for all new behavior |

Unchanged deployment assets: `sahayak-backup.*`, `sahayak-restore-rehearsal.*`,
and the runtime unit `deploy/cloud/runtime/sahayak-lite.service` (owned
elsewhere; it already has `Restart=always`, `TimeoutStopSec=30`, and the
persistent data-root layout). `systemd` watchdog activation needs the drop-in
installed on the VPS (owner action, see below).

## What was missing and what now handles it

### 1. Stale single-instance lock after crash

Already implemented in the accepted Phase 6 baseline and preserved:
`apps.run_lite.acquire_single_instance_lock()` uses a POSIX `flock` on
`data/sahayak.lock`; the kernel releases the lock on crash/reboot even though
the PID file remains, so a stale PID file cannot block restart, while a live
holder still refuses a second instance. The Windows `O_CREAT|O_EXCL` behavior is
unchanged. `release_single_instance_lock()` deliberately keeps the POSIX path
in place to avoid an unlink race.

### 2. Abandoned DB claims after process restart

- **New:** `recover_abandoned_claims(deps)` in `core/gateway/outbox.py`, called
  once by `apps/run_lite.py` **after** acquiring the single-instance lock and
  before starting any loops/queue work. It returns any `outbox.status='sending'`
  row (left by a dead dispatcher) to `pending` with `locked_until=NULL`, and
  releases retained `claim_token`/`claimed_at` on `events.status='pending'`
  rows. No row, payload, message, or ledger is deleted. Processed/failed events
  are untouched. The normal dispatcher immediately re-enqueues released events
  and sends due outbox rows.
- **New:** expired-claim recovery now also handles `locked_until IS NULL` and
  uses bound Python UTC time instead of relying on SQL `now()`. Pending outbox
  rows with `next_try_at IS NULL` are treated as due rather than stranded.
- **New:** batch claims renew each row's lease with a conditional UPDATE
  (`id`, `status='sending'`, previous `locked_until`) immediately before the
  network send. A dispatcher that lost ownership (expired/reclaimed by another
  dispatcher) skips the item instead of double-sending it. The claim lease is
  now 300s (one bounded Telegram send + bounded R2 recovery); restart recovery
  is still immediate through the startup hook instead of waiting for the lease.
- Existing expired-claim and event-lease recovery in `dispatch_outbox()` still
  runs on every dispatcher sweep, preserving at-least-once semantics and the
  accepted conditional `pending -> sending` (`rowcount == 1`) claim.

### 3. Process supervision, Telegram connectivity, and graceful stop

- **New:** `run_lite` supervises its components: `poller` restarts after an
  unexpected exit (including the accepted 409 "another poller" stop) with a 30s
  delay, `dispatcher` restarts after 1s, and the enabled scheduler restarts
  after 5s. The behavior is configurable only through code constants/tests; no
  new app setting was added, so the `.env.example`/`Settings` mirror stays
  exactly as accepted.
- **New:** SIGINT/SIGTERM install loop signal handlers and set a stop event
  instead of terminating abruptly. `shutdown_runtime()` then:
  1. closes the stop gate and sends systemd `STOPPING=1`;
  2. cancels supervised components and waits with a bounded deadline (20s
     default, below the runtime unit's `TimeoutStopSec=30`);
  3. closes `InlineQueue`, cancelling queued jobs so `process_event`'s
     cancellation path calls `release_event` (the event becomes immediately
     claimable on restart instead of waiting out the 600s event lease);
  4. cancels tracked background agent tasks (their cancellation kills the
     subprocess tree);
  5. closes adapters/queue and disposes the SQLite engine;
  6. atomically writes a final `runtime-status.json` in state `stopped`.
- **New:** optional provider-agnostic `sd_notify` support in `run_lite`
  (`SystemdWatchdog`) using only the standard service-manager variables
  `NOTIFY_SOCKET`, `WATCHDOG_USEC`, and `WATCHDOG_PID`. It sends `READY=1`,
  periodic `WATCHDOG=1` (every `WATCHDOG_USEC/3`), and `STOPPING=1`. Without
  `NOTIFY_SOCKET` it is a silent no-op, so another supervisor can be used.
  The runtime unit still has `Restart=always`; with the drop-in
  `deploy/cloud/operations/sahayak-lite.service.d/watchdog.conf` installed as
  `/etc/systemd/system/sahayak-lite.service.d/watchdog.conf`, a wedged event
  loop stops pings and systemd marks the unit failed and restarts it.

### 4. Health checks and operational status JSON without external alerting

- **New:** `run_lite` writes `data/runtime-status.json` atomically (0600,
  temp-file + `os.replace`) at startup, on every heartbeat (15s default, or
  `WATCHDOG_USEC/3` when systemd watchdog is active), and on shutdown. Schema
  `sahayak.phase06.runtime-status.v1` contains only allowlisted operational
  metadata: `pid`, `state`, timestamps, and per-component `running`/`ticks`/
  `restarts`/`errors`. It never includes env values, tokens, chat ids, message
  text, goals, or payloads.
- **New:** `python scripts/cloud_ops.py status --data-root /var/lib/sahayak/data`
  produces read-only JSON (`sahayak.phase06.status.v1`) with:
  - SQLite preflight (`integrity_ok`, `foreign_key_violations`, `startup_safe`,
    `missing_tables`) plus aggregate counts by status: outbox statuses and
    `expired_sending`, event statuses and `stale_pending`, task statuses,
    schedule enabled/disabled/due counts;
  - runtime heartbeat state/age/freshness and lock-file PID presence;
  - no `payload`, `chat_id`, `goal`, text, memory, or credential columns are
    selected or printed. Queries use a read-only SQLite connection.
  Exit code: `0` healthy, `1` unhealthy (failures listed), `2` invalid
  invocation/path.
- **New:** `cloud_ops.py monitor --status-file <path> --max-heartbeat-age-seconds 300`
  adds heartbeat validation to the existing health check (missing, malformed,
  wrong-schema, stale, or non-`running` state fails). When `--status-file` is
  omitted, the old monitor contract is unchanged. The shipped
  `sahayak-monitor.service` now passes the runtime status path so the
  five-minute timer detects a silently wedged runtime via systemd/journal
  state, with no external notification service required.

## Operational commands (read-only / offline-safe)

```bash
# Aggregate health + recovery state (JSON, no personal data)
/opt/sahayak/current/.venv/bin/python /opt/sahayak/current/scripts/cloud_ops.py \
  status --data-root /var/lib/sahayak/data --max-heartbeat-age-seconds 300

# Existing health preflight, now including the runtime heartbeat
/opt/sahayak/current/.venv/bin/python /opt/sahayak/current/scripts/cloud_ops.py \
  monitor --data-root /var/lib/sahayak/data \
  --status-file /var/lib/sahayak/data/runtime-status.json \
  --max-heartbeat-age-seconds 300

# Inspect the runtime heartbeat file directly (no secrets)
python -m json.tool /var/lib/sahayak/data/runtime-status.json

# Service/timer visibility
systemctl status sahayak-lite.service sahayak-monitor.timer
journalctl -u sahayak-lite.service -u sahayak-monitor.service --since today

# Existing integrity-verified backup and disposable restore rehearsal
/opt/sahayak/current/.venv/bin/python /opt/sahayak/current/scripts/cloud_ops.py \
  backup --data-root /var/lib/sahayak/data --backup-dir /var/lib/sahayak-backups
```

## Recovery behavior by scenario

| Scenario | Expected automatic behavior |
|---|---|
| Process crash / reboot / OOM | systemd `Restart=always` starts a new `run_lite`; POSIX `flock` releases with the old kernel process; startup resets abandoned `sending` outbox rows and pending event claims immediately; dispatcher re-enqueues and delivers; installed systemd watchdog handles a wedged (alive but non-responsive) event loop. |
| SIGTERM / systemd stop | Signal handler sets stop event; bounded shutdown cancels components, releases event claims via `process_event` cancellation, cancels agent task process trees, closes resources, writes `stopped` status, releases lock; systemd does not restart a clean stop. |
| Telegram poller stops (409 or unexpected return) | Supervisor logs `lite.component_exited` and retries polling after 30s; dispatcher/scheduler remain available. There must still be exactly one polling consumer (single-instance lock + no compose poller). |
| Outbox row left `sending` | Startup reset makes it `pending` immediately; without restart, expired or NULL `locked_until` is recovered on the next 1s dispatcher sweep. A row whose send completed but whose outcome commit was lost is resent (at-least-once, documented). |
| Pending event left claimed | Startup clears the dead process's token; without restart, the event lease expires after 600s and the dispatcher re-enqueues it. |
| Scheduled occurrence interrupted | Scheduler lease expires after `SAHAYAK_SCHEDULER_LEASE_SECONDS` (default 900s), the same journaled `Task` id is reclaimed, and the deterministic inbox event re-enqueue is idempotent (no duplicate occurrence row). |
| Document missing after restart | Outbox still holds the absolute path and dedupe key; if R2 is enabled and the task slug matches, checksum-verified recovery materializes the file before Telegram send; otherwise retries/backoff and existing dead-letter behavior apply. |
| Runtime heartbeat stale or stopped | `cloud_ops.py status` returns unhealthy and `sahayak-monitor.service` exits nonzero; systemd watchdog drop-in (if installed) restarts `sahayak-lite.service`. |

## Railway container restarts and persistent volume (`/data/sahayak`)

`deploy/railway/entrypoint.sh` (invoked by `Dockerfile.railway`, owned by the
Railway packaging workstream) launches the same accepted single-process stack:
SQLite + `InlineQueue` + Telegram polling + durable scheduler/outbox.

- **Persistent layout.** `SAHAYAK_DATA_ROOT` defaults to `/data/sahayak` and
  must be absolute. It holds `sahayak.db`, `sahayak.lock`,
  `runtime-status.json`, `agent-tasks/`, `hermes-skills/`, and `state/...`.
  `SAHAYAK_LITE_DATA_DIR` defaults to the same root; `DATABASE_URL` defaults to
  `sqlite+aiosqlite:////data/sahayak/sahayak.db`. Passed absolute
  `DATABASE_URL`, `SAHAYAK_TASK_RESULTS_DIR`, `SAHAYAK_TASK_SKILLS_DIR`,
  `LLM_BUDGET_STATE_PATH`, and `SAHAYAK_TASK_LEDGER` values are preserved;
  relative paths, non-SQLite URLs, and `QUEUE_BACKEND`/`TELEGRAM_MODE` values
  outside `inline`/`polling` are refused. Required app env
  (`TELEGRAM_BOT_TOKEN`, `OWNER_TELEGRAM_ID`, `MASTER_ENCRYPTION_KEY`) must be
  present and non-placeholder; only variable names are logged, never values.
- **Startup order.** The entrypoint normalizes/validates boolean flags and
  rejects whitespace-only or placeholder values without logging values. It
  creates the persistent directories, requires every runtime/DB path to remain
  under `SAHAYAK_DATA_ROOT` with no `.`/`..` segments (and refuses a symlinked
  data root, SQLite file, or lock file), runs
  `python -m apps.persistence_audit --database <db>` when the DB file exists
  (first boot skips audit because `run_lite` creates the schema), validates the
  owner-supplied bridge ledger+marker pair with
  `scripts/cloud_ops.py validate-auth-pair` when the bridge is enabled, checks
  the single-instance lock with `python -m apps.run_lite --check-lock
  --lock-file <lock>`, then `exec python "$APP_DIR/scripts/railway_supervisor.py"`
  (PID 1 is the supervisor; it forwards SIGTERM to the app and auxiliary
  children). The bridge rejects placeholder tokens, requires
  `SAHAYAK_BRIDGE_TOKEN != TOKEN_HARBOR_API_KEY`, and the optional worker proxy
  requires a distinct non-placeholder token and `SAHAYAK_BRIDGE_ENABLED=true`.
- **Supervisor child failures.** The supervisor starts the local Token Harbor
  bridge (loopback), optional worker proxy (private Railway address), and
  `apps.run_lite` with the provider key removed from the app environment and the
  local bridge URL/token injected instead. If the app or an auxiliary child
  exits unexpectedly, the supervisor exits nonzero so Railway's
  `restartPolicyType = "ALWAYS"` restarts the service; SIGTERM/SIGINT stop the
  app first with a bounded 25s grace so SQLite/WAL shutdown can finish, then
  stop the auxiliary children and exit 0.
- **Lock semantics across container restarts.** A PID file persists on the
  volume while a new container resets its PID namespace, so PID values are
  never trusted for staleness (`kill -0` is not used). POSIX startup and
  preflight use `flock(LOCK_EX|LOCK_NB)` on the existing inode. A live owner
  keeps the lock and duplicate startup fails closed; a dead container releases
  the kernel lock even though the PID file remains, so startup safely
  truncates/overwrites the stale PID without unlinking (no unlink/recreate
  race). Windows keeps its existing `O_CREAT|O_EXCL` behavior.
- **Graceful shutdown and SQLite WAL.** SIGTERM/SIGINT cancels supervised
  components, closes `InlineQueue` (releasing event claims), cancels tracked
  agent task process trees, closes adapters, runs
  `PRAGMA wal_checkpoint(TRUNCATE)` before engine disposal, writes `stopped`
  runtime status, and releases the lock. WAL frames are folded into the main
  database before restart or backup.
- **Backups and restore rehearsal.** `scripts/cloud_ops.py` remains valid
  (SQLite online backup API + integrity audit + private manifest; rehearsal
  restores only into a new disposable directory). No periodic backup process
  runs inside the runtime; use Railway cron/one-off:
  `sh deploy/railway/entrypoint.sh backup` (data root `/data/sahayak`, default
  backup dir `/data/sahayak-backups`, outside the live root) or
  `python scripts/cloud_ops.py backup --data-root /data/sahayak --backup-dir
  /data/sahayak-backups`. Because the Railway volume is mounted at
  `/data/sahayak`, the default sibling backup directory is only persistent if a
  separate volume is mounted there (or pass `SAHAYAK_BACKUP_DIR` pointing at a
  mounted persistent path); otherwise download the backup via `railway volume
  files download` or use a one-off job and retain the archive outside the
  ephemeral container. Rehearse one-off with
  `python scripts/cloud_ops.py rehearse --backup-dir /data/sahayak-backups
  --target-parent /tmp/sahayak-rehearsal` (disposable parent).
- **Cloudflare R2 archival stays optional and non-gating.** R2 remains disabled
  by default; startup preflight and backups do not require R2 settings, and R2
  failures never block SQLite/InlineQueue/polling delivery. When enabled,
  checksum-verified recovery remains a best-effort pre-send path.
- **Railway-specific items not verified here.** No live Railway deploy, volume
  mount ownership/permissions check, container restart/redeploy, cron backup
  run, `Dockerfile.railway` build, or SIGTERM delivery through the actual
  Railway runtime was performed; tests use temp dirs, shell syntax/stubs, and
  fakes. Dockerfile wiring to `deploy/railway/entrypoint.sh` belongs to the
  Railway packaging workstream.

## Deployment / owner-only steps (not performed here)

1. **Install the watchdog drop-in on the VPS (owner/coordinator):**
   copy `deploy/cloud/operations/sahayak-lite.service.d/watchdog.conf` to
   `/etc/systemd/system/sahayak-lite.service.d/watchdog.conf`, then
   `systemctl daemon-reload` and restart `sahayak-lite.service` during an
   approved deployment window. The runtime unit itself was not edited here.
2. **Install updated operations units** (`sahayak-monitor.service` with
   `--status-file`) and reload/restart the monitor timer through the normal
   owner-approved deployment procedure.
3. **Confirm the runtime working directory** is `/var/lib/sahayak` so
   `data/runtime-status.json` resolves to
   `/var/lib/sahayak/data/runtime-status.json` as passed by the monitor unit.
   The path is fixed in code (no new env/settings key was added because
   `core/config.py`/`.env.example` are outside this workstream); if deployment
   changes `WorkingDirectory`, the monitor path must be updated with it.
4. **Real VPS verification** remains owner/VPS-only: Linux `flock` crash probe,
   systemd watchdog restart with the drop-in, SIGTERM graceful stop, real
   Telegram polling token/Ollama inference, optional R2 bucket credentials, and
   production cutover. Local tests use fakes and disposable SQLite only.

## Operational limitations and known gaps outside this workstream

- **No external alert channel.** Health visibility is systemd unit/journal
  failure, the five-minute monitor timer, and the `status` CLI. There is no
  email/Slack/push notifier; an owner can watch `systemctl is-failed` or forward
  journal output externally. No public port or inbound Telegram webhook is
  opened.
- **Interrupted agent tasks are not fully journaled across a crash.**
  `apps/agent_tasks.py` starts the background subprocess after only committing
  the acknowledgment outbox row; a crash after the ack but before the manifest
  summary/artifact rows are enqueued leaves the owner with the ack and no final
  notice. Completed manifests whose outbox rows were committed still deliver
  after restart, and missing R2-archived artifacts recover before send. Full
  interrupted-agent-task reconciliation needs a durable task journal in
  `apps/agent_tasks.py` (owned outside this workstream) and is not implemented.
- **Scheduler recovery delay.** The scheduler engine recovers a crashed
  occurrence on lease expiry (up to 15 minutes by default) rather than
  immediately at startup. Shortening `SAHAYAK_SCHEDULER_LEASE_SECONDS` is a
  deployment setting; changing engine lease semantics is outside this
  workstream. No occurrence is lost or duplicated by this behavior.
- **At-least-once delivery.** Crash between Telegram success and the outbox
  outcome commit (or restart reset of a `sending` row) can resend a message or
  document. Exactly-once external delivery is not claimed and was not
  introduced.
- **Runtime unit ownership.** `deploy/cloud/runtime/sahayak-lite.service` is
  owned by another workstream; this workstream added only the drop-in under
  `deploy/cloud/operations/`. If the deployment procedure does not install the
  drop-in, systemd `Restart=always`/monitor timer still cover crash and stale
  heartbeat detection, but a wedged event loop is only detected by the monitor
  heartbeat age, not automatically restarted by systemd watchdog.
- **Windows host.** The offline test suite runs on Windows with POSIX `flock`
  semantics simulated in unit tests and the real cross-process POSIX probe
  skipped (existing `UNTESTED` item); the loop's signal/watchdog behavior is
  exercised with fakes. Systemd units are not runnable on Windows.
- **No change to credentials/state policy.** `runtime-status.json` and status
  output are secret-free; live credentials stay in the owner-installed service
  environment and were not read or modified.
