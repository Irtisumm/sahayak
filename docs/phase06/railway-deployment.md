# Railway Service Deployment — Phase 06

Status: **Railway Trial service `sahaya-trial` is running with real Telegram test
credentials, `RAILWAY_TOKEN` project token, worker proxy, and checkpoint
`sahaya-hermes-worker-v5`. A new owner-approved rolling 24-hour trial
authorization (300 requests / 10,000,000 input / 500,000 output / $1, Token
Harbor `qwen3.7-flash`) is active on a separate ledger path; the fixed-expiry
app-side guard was replaced with permanent rolling-window enforcement. Live
cloud chat, persistent memory, real-source research + PDF, website, software
CLI + tests, PDF/XLSX generation, Telegram document delivery, learned skill
create/reuse, scheduled automation, restart persistence, and the corrected
three-workbook Excel acceptance have passed.
Independent owner laptop-off retest is the remaining verification step.
Production cutover and production bot/database/ledger changes have not occurred;
the production application and bot remain untouched. No nested Docker is required
by the Railway service container; isolated worker execution uses Railway
Sandboxes booted from a verified checkpoint.**

## Files

- `Dockerfile.railway` — locked-production image (`python:3.14.11-slim` tag
  verified on Docker Hub; `uv sync --frozen --no-dev` from `uv.lock`), non-root
  UID/GID `10001`, no nested Docker, no Ollama requirement, explicit runtime copy
  list. Copies the local Token Harbor bridge, bridge proxy, supervisor, and
  entrypoint needed at runtime; no secrets, tests, docs, or production state.
- `railway.toml` — Dockerfile builder, `/app/deploy/railway/entrypoint.sh`,
  `restartPolicyType = "ALWAYS"`, `restartPolicyMaxRetries = 10`; no public HTTP
  healthcheck or domain, single replica implied.
- `deploy/railway/entrypoint.sh` — owned by the recovery specialist and not edited
  here; validates real env without logging values, forces inline/polling topology
  and absolute persistent paths, audits an existing SQLite DB, runs lock preflight,
  requires an unchanged owner-supplied rolling authorization ledger+marker pair,
  then execs `scripts/railway_supervisor.py`.
- `scripts/railway_supervisor.py` — owned by the supervisor specialist and not
  edited here; starts the Token Harbor bridge on loopback, optionally starts the
  private-network worker proxy with a distinct worker token, starts `apps.run_lite`
  without any provider key, and propagates shutdown/child failures.
- `deploy/railway/railway.env.example` — placeholder-only variables; real secrets
  are owner-set in Railway Variables/dashboard and never committed or printed.
- `deploy/railway/prepare_staging.py` — reproducible safe upload-context builder:
  creates a directory whose root `Dockerfile` is `Dockerfile.railway`, copies only
  runtime build inputs, and excludes credentials/runtime state. **Local `railway up`
  does not reliably apply `railway.toml` `dockerfilePath`; never deploy from the
  repository root, because its legacy root `Dockerfile` is the old API image.**
- `deploy/railway/rollback-plan.md` — owner-only rollback preparation, volume
  snapshot caveat, and last-known-good redeploy procedure.
- `deploy/railway/cutover-plan.md` — exact owner-approved cutover/rollback
  procedure for the ORIGINAL Telegram bot, including the single-poller
  guarantee, measured monthly cost, and estimated downtime.
- `tests/test_phase06_railway_deploy.py`,
  `tests/test_phase06_railway_bridge_supervision.py`,
  `tests/test_phase06_lite_runtime.py` — offline packaging/secret/supervision tests.

## Verified Railway facts (accessed 2026-12-15)

Official docs:

- <https://docs.railway.com/reference/config-as-code> (accessed 2026-12-15):
  `railway.toml` is auto-discovered; `build.builder` supports `DOCKERFILE` and a
  custom `dockerfilePath`; `deploy.startCommand`, `restartPolicyType`
  (`ON_FAILURE|ALWAYS|NEVER`) and `restartPolicyMaxRetries` are valid. The page
  marks Config as Code deprecated but states legacy files work until 2027-01-01.
- <https://docs.railway.com/reference/pricing> (accessed 2026-12-15):
  Trial gets one-time **$5** credit; Trial per-service limits are 1 replication,
  1 GB RAM, 2 vCPU, 1 GB ephemeral storage, **0.5 GB volume storage**, 4 GB image
  size. Rates: container RAM $10/GB/month, CPU $20/vCPU/month, volume storage
  $0.15/GB/month; Sandbox/VM rates are double container CPU/RAM and are metered
  per minute while alive/waiting. Trial volume data is deleted 30 days after
  expiry. Ongoing 24/7 operation beyond the trial credit needs an owner-approved
  paid plan; no paid plan was purchased or activated.

Verified authenticated with `npx @railway/cli` v5.88.0 (account Green Leaf,
workspace Green Leaf's Projects):

- Project `nurturing-embrace` (`3dacb88b-4976-4b17-a691-522fe525fbda`) with one
  `production` environment (`5b2b6089-7798-49a6-af5d-2c1c578380d8`). Initial
  read-only inspection (before owner-authorized provisioning) found no existing
  services, volumes, sandboxes, templates, or checkpoints; no existing production
  resource was modified. Trial usage after the early controlled Sandbox tests was
  about $0.003; current usage is recorded in the controlled-trial state below.
- `railway up [PATH] --detach --json` uploads/deploys local source without a
  GitHub push; `railway volume add --service <svc> --mount-path /data/sahayak
  --json` and volume file upload/download exist.
- Controlled default Sandbox verified: Ubuntu 26.04 x86_64, Python 3.14.11,
  Docker 29.1.2 with live daemon, nested container execution succeeded. Checkpoint
  create/restore verified (`sahaya-hermes-worker-v1` through v5); all test
  Sandboxes destroyed.
- `railway sandbox template build` failed on Railway even for `echo hello` (status
  FAILED, no detail). The checkpoint workflow is the verified path.
- Built `hermes-worker:zk4417-acceptance` (2.03 GB) inside a Sandbox from pinned
  Hermes `d569a99`: non-root UID 10001, PDF/XLSX smoke passed, Hermes CLI works.
  Sandbox dry-run task returned a valid manifest/artifact archive and cleanup.

Current controlled-trial state (verified 2026-12-18):

- Service `sahaya-trial` (`33bea5d4-13aa-4a52-a798-110411f9f22c`) and volume
  `sahaya-trial-volume` (`efc7e84d-bc43-4010-b7f9-bb9d801c6d50`, mount
  `/data/sahayak`) remain in project `nurturing-embrace`, environment `production`.
  The service is **online** with one replica (`deploymentId:
  d85b224a-3ad7-49e1-857c-b3c15772a760`) for the owner laptop-off test; stop it
  after that window with `railway down --service sahaya-trial --yes`. The trial
  credit is finite; monitor Railway dashboard usage (container + Sandbox).
- Credentials were verified by presence/format only: real `TELEGRAM_BOT_TOKEN`
  (`@SahayakCloudTestBot`), real numeric `OWNER_TELEGRAM_ID`, and `RAILWAY_TOKEN`.
  The owner originally saved a project token under `RAILWAY_API_TOKEN`; that name
  is for workspace/account tokens, so the same secret was moved securely to
  `RAILWAY_TOKEN` and the misnamed variable removed. `TOKEN_HARBOR_API_KEY`,
  `SAHAYAK_BRIDGE_TOKEN`, and distinct `SAHAYAK_WORKER_PROXY_TOKEN` remain set.
- The owner approved a **new rolling 24-hour trial authorization**: 300 requests /
  10,000,000 input / 500,000 output / $1 maximum using Token Harbor
  `qwen3.7-flash`. It is a separate ledger pair at
  `/data/sahayak/state/authorization/rolling_authorization_20261218.json` and
  `rolling_authorization_20261218.auth.json` (local backup
  `sahayak-backups/trial-authorization-approved-20261218`, ledger SHA-256
  `2310a4f8...`, marker SHA-256 `dc1344b...`, zero usage at activation, container
  validation `{"ok": true}`). Previous records
  `daily_budget.json`, `daily_budget.auth.json`, and `llm_budget_state.json` were
  archived to `sahayak-backups/trial-authorization-20261216-final-archive/` and
  left untouched on the volume. Production ledger remains untouched.
- Permanent rolling enforcement is active on both sides: bridge env caps are
  300 / 10M / 500k / $1 with lower-only validation, and app-side guard uses
  `LLM_BUDGET_MAX_REQUESTS=300`, `LLM_BUDGET_MAX_INPUT_TOKENS=10000000`,
  `LLM_BUDGET_MAX_OUTPUT_TOKENS=500000`, `LLM_BUDGET_MAX_COST_USD=1`,
  `LLM_BUDGET_ROLLING_WINDOW_SECONDS=86400`; both show `expires_epoch=None` and
  rolling window 86400. The prior root cause of the Dec 18 normal-chat failure was
  the fixed-deadline app budget expiring at 2026-12-17 16:50:11 UTC while
  `/start` bypassed the LLM; that conflicting fixed-expiry guard is removed.
  Current bridge usage after the Excel acceptance runs is **169 requests /
  2,207,090 input / 82,165 output / $0.07689**; app-side guard is 12 requests /
  12,458 input / 5,725 output / $0.00112. Limits are never increased
  automatically.
- **Verified backups (2026-12-18):**
  - Original local production bot:
    `sahayak-backups/production-bot-20261218/backup-20261218T135525Z-0ed6e64d`
    (47 files, SQLite `integrity_check=ok`, 0 foreign-key violations,
    disposable restore rehearsal OK).
  - Live Railway trial:
    `sahayak-backups/railway-trial-backup-20261218T135638Z-c647280a.tar`
    (910 KB, SHA-256
    `da59df0941d2b66a8b6396e52a8e262a8da954ec24bc95e8feb501e32911629e`,
    76 files, SQLite `integrity_check=ok`, disposable restore rehearsal OK).
  - No production cutover was performed; these snapshots are migration
    preparation/rollback assets only.
- **Live capabilities passed:**
  - Normal cloud chat: Token Harbor answer per request; Telegram outbox `sent`.
  - Persistent memory: learn/recall (`আমি ঢাকায় থাকি` -> `আপনি ঢাকা থাকেন।`) and
    recall survived a real Railway restart; live DB has facts/prefs/tombstones.
  - Autonomous research: two live Wikipedia REST fetches succeeded and produced a
    valid PDF (`research_bd.pdf`) with both source URLs.
  - Website creation: `index.html`, `style.css`, `script.js` generated and
    delivered; required sections/filter/media query verified.
  - Software creation: `expense_cli.py`, tests, `pytest_output.txt` generated;
    **4 passed**; all delivered.
  - PDF/XLSX/document: `delivery_check.pdf` + `delivery_check.xlsx` (and script)
    passed structure checks, manifest SHA-256 matched, Telegram documents `sent`
    with captions.
  - Learned skill: `acceptance-note-summarizer-v1` created via `skill_manage`,
    persisted under `/data/sahayak/hermes-skills`, reused with required
    `SKILL-USED` output and survived restart.
  - Scheduled automation: one-time schedule fired, calculator reply
    `[calculator] ফলাফল: 81`, outbox `sent`, no Token Harbor spend.
  - Restart persistence: SQLite/task artifacts/skills/schedules/outbox and both
    rolling budgets preserved across real redeploy; all runtime components healthy.
  - Excel acceptance (final): the failed owner request `task-b8494c71ea9b826e`
    was a Hermes turn-limit exit 1 after a valid 8,540-byte `monthly_expenses.xlsx`
    had already passed validation; the runner rejected the nonzero exit and the
    app sent a failure notice without delivering the workbook. Checkpoint v5
    now recovers validated non-empty deliverables when Hermes exits 1 at its
    turn ceiling with no concrete error frame, supplies a deterministic summary
    if the model produced none, and keeps genuine error-frame exits failed. The
    custom-task prompt asks for live spreadsheet formulas (no self-referencing
    ranges), one reopen verification pass, and cleanup of temporary helper files.
    Final three live workbooks through the normal Telegram pipeline: monthly
    expense tracker (2 sheets, 12 SUM/SUMIF formulas), student attendance (10
    count/percentage formulas), and inventory/profit calculator (2 sheets, 32
    revenue/profit/summary formulas). All reopened with openpyxl 3.1.5, zero
    self-referencing formulas, manifest SHA-256 matched, Telegram documents
    `sent`; the inventory rerun also exercised live turn-limit recovery. Outbox
    total was 96/96 `sent`, pending events 0, zero active Sandboxes; temporary
    diagnostic SSH key removed.
- Hermes/Sandbox fixes: checkpoint **v5** builds on v3's UID-10001 skills/results
  ownership repair and bundled `sahayak-bridge` provider plugin (validated with
  `hermes auth add sahayak-bridge`) with the Excel/turn-limit recovery and
  spreadsheet prompt guidance in `/opt/sahayak/run_acceptance.py`; v1-v4 are
  preserved for rollback. Host runner filters bundled worker skills
  out of persistent learned-skill state (fixing a live >2 MiB sync failure after
  the first task), tolerates nonzero wrapper exits while extracting manifests,
  defaults to checkpoint v3, and proxy timeout is 120s. All task Sandboxes were
  destroyed; zero active Sandboxes remain.
- Real owner-originated Telegram inbound was confirmed: `/start` processed with the
  correct welcome message, and the failed normal-chat message was traced to the
  expired app guard above. After the fix, live cloud chat was verified and the
  service remains online for the owner's independent laptop-off retest.
- Production ledger at `sahayak-phase02/benchmarks/hermes/daily_budget.json`
  remains untouched (37 requests used, auth id unchanged); production repository
  HEAD remains `0f6a2c69ad6830f97374e241dd4de730f1b8c83b`.

Remaining **unverified / external checks**:

- Owner laptop-off verification after the fixed rolling guard (send a real
  Telegram message to `@SahayakCloudTestBot` while the laptop is off).
- Beacon publish and Cloudflare R2 operations remain optional and untested.
- Termination-grace timing (`drainingSeconds` remains unset); allow at least 25-30s
  for the supervised shutdown described below.
- Durable backup requires volume download or an owner-approved external target;
  `/data/sahayak-backups` is ephemeral on Railway.

## Runtime process model (no nested Docker)

### Reproducible Railway deployment procedure

```bash
python deploy/railway/prepare_staging.py \
  --destination "C:/Users/ASUS OLED/projects/sahayak-phase06-railway-stage" --replace
cd "C:/Users/ASUS OLED/projects/sahayak-phase06-railway-stage"
railway up . --path-as-root --service sahaya-trial --detach --json
```

The staging directory's root `Dockerfile` is byte-identical to `Dockerfile.railway`
and the staged `railway.toml` is normalized to `dockerfilePath = "Dockerfile"` so
either config-aware or default-root-Dockerfile Railway resolution selects the same
correct image; `prepare_staging.py` tests enforce that, exclude `benchmarks/cloud/`,
budgets, tests/docs/secrets/databases, and refuse to delete unowned destinations. The
repository root `Dockerfile` is intentionally retained as the unrelated legacy API
image; only the staged upload path may be deployed to Railway.

### Root-only volume ownership initialization

Railway named volumes are mounted root-owned. The container starts as root only
long enough for `entrypoint.sh` to verify `SAHAYAK_DATA_ROOT` is exactly the
`/data/sahayak` mount, non-recursively adjust that root plus files found with
`find -P` (`-xdev`, excluding symlinks), and immediately re-exec itself via
`setpriv --reuid=10001 --regid=10001 --clear-groups`. Any custom data root under
root UID fails closed; no application/supervisor process runs as root, and
existing symlinks are never followed/chowned. Railway builds with this fix were
verified (`sha256:088ffdc3…`); runtime later moved to us-west2 only when an
incorrect `scale` region attempt rebuilt it, so replica control must use the
deployment's actual region.

`entrypoint.sh` -> `exec python scripts/railway_supervisor.py` (PID 1, handles
SIGTERM/SIGINT) manages:

1. **Local Token Harbor bridge** — `benchmarks/hermes/bridge_serve.py`, loopback
   `127.0.0.1:8791`, the only process holding `TOKEN_HARBOR_API_KEY`. It uses the
   rolling owner ledger `/data/sahayak/state/authorization/daily_budget.json` plus
   matching `daily_budget.auth.json` marker. Built-in defaults remain 200 requests /
   4M input / 200k output tokens / $0.10 cost per rolling 24h; the
   `SAHAYAK_BRIDGE_MAX_REQUESTS`, `SAHAYAK_BRIDGE_MAX_INPUT_TOKENS`,
   `SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS`, and `SAHAYAK_BRIDGE_MAX_COST_USD` env vars
   may only lower those defaults and refuse invalid/increased values. The
   controlled trial uses the approved rolling 24h 300 / 10,000,000 / 500,000 / $1
   scope (previous 40 / 400,000 / 40,000 / $0.05 accounting records preserved).
2. **Lite runtime** — `python -m apps.run_lite` (SQLite + InlineQueue + Telegram
   polling + scheduler), single-instance `flock`, graceful bounded shutdown. The
   supervisor strips `TOKEN_HARBOR_API_KEY` from this child and injects
   `LLM_CLOUD_BASE_URL=http://127.0.0.1:8791/v1` plus `LLM_CLOUD_API_KEY` from
   `SAHAYAK_BRIDGE_TOKEN`.
3. **Private worker proxy** — `deploy/cloud/hermes/bridge-proxy/bridge_proxy.py`
   starts when `SAHAYAK_WORKER_PROXY_ENABLED=true` and binds the private Railway
   address (`RAILWAY_PRIVATE_DOMAIN` or explicit `SAHAYAK_PROXY_LISTEN_HOST`) with
   a distinct `SAHAYAK_WORKER_PROXY_TOKEN`; no nested Docker. Entrypoint writes the
   scoped worker token to an ephemeral `/run/sahayak/hermes-worker.token` (never
   persistent backup state) and requires a Railway API token for Sandbox CLI calls.
4. **Hermes Sandbox task runner** — `scripts/railway_sandbox_task_runner.py` uses
   the verified `sahaya-hermes-worker-v5` checkpoint (v5 adds turn-limit
   validated-deliverable recovery and spreadsheet formula/cleanup prompt guidance;
   v3 added the UID-10001 skills/results ownership fix and bundled the updated
   `sahayak-bridge` provider plugin; v1-v4 remain for rollback), joins private
   networking, sends only scoped bridge bootstrap variables via a mode-0600 temp
   env file, executes `deploy/railway/sandbox_checkpoint_task.py` in the Sandbox,
   and retrieves bounded artifact + learned-skill archives. The in-Sandbox wrapper
   runs the existing acceptance harness with the preloaded
   `hermes-worker:zk4417-acceptance` image, forwards worker HTTP through the
   default Docker gateway to the private bridge proxy, and never receives the
   provider key. The Sandbox is destroyed on every normal/error timeout path;
   idle timeout 5 minutes is the orphan-cost backstop.

## Image design, locked install, and secret exclusion

- Multi-stage build; runtime copies `/opt/venv` from the builder. Dependencies come
  only from `uv.lock` via `uv sync --frozen --no-dev`; no `pip install .` resolution,
  no dev/test deps, no `cloud-r2` extra.
- Explicit runtime copy set: `apps/`, `core/`, `migrations/`, `prompts/`, `scripts/`
  (including `railway_supervisor.py` + `cloud_ops.py`),
  `deploy/railway/entrypoint.sh`, `benchmarks/hermes/bridge_serve.py`,
  `deploy/cloud/hermes/bridge-proxy/bridge_proxy.py`, `pyproject.toml`, `uv.lock`,
  `README.md`, `alembic.ini`.
- Never baked: `.env` / `.env.*`, `var/`, `data/`, `benchmarks/cloud/`, other
  `benchmarks/` files/ledgers, other `deploy/cloud/` files, `deploy/phase05-acceptance/`,
  `tests/`, `docs/`, caches, logs, credentials/tokens. `benchmarks/cloud/_creds` is
  absent by design; `bridge_serve.py` falls back to `TOKEN_HARBOR_API_KEY` env.
- `.dockerignore` (owned elsewhere) excludes `.env`, `.env.*`, `data/`, `var/`,
  `logs/`, `backups/`, `tests/`, `docs/`, `.git/`, caches. It does not exclude
  `benchmarks/` or `deploy/cloud/` from the upload context, so the explicit Dockerfile
  COPY whitelist is the boundary that keeps them out of the image.

## Persistent layout (volume mount `/data/sahayak`)

| Purpose | Path |
|---|---|
| SQLite database | `/data/sahayak/sahayak.db` |
| Single-instance lock | `/data/sahayak/sahayak.lock` |
| Runtime status heartbeat | `/data/sahayak/runtime-status.json` |
| Task artifacts/results | `/data/sahayak/agent-tasks` |
| Learned skills | `/data/sahayak/hermes-skills` |
| Active rolling authorization ledger | `/data/sahayak/state/authorization/rolling_authorization_20261218.json` |
| Matching activation marker (required) | `/data/sahayak/state/authorization/rolling_authorization_20261218.auth.json` |
| Active app-side rolling budget state | `/data/sahayak/state/llm_budget_state_20261218.json` |
| Historical (preserved, inactive) | `daily_budget.json`, `daily_budget.auth.json`, `llm_budget_state.json` |

The 0.5 GB Trial volume cap is finite; monitor free space/artifacts. The entrypoint
refuses missing/mismatched ledger+marker pairs and never creates, renews, extends,
or edits authorization terms. The approved trial pair is already uploaded unchanged
and validated on the volume; keep `SAHAYAK_BRIDGE_LEDGER == SAHAYAK_TASK_LEDGER`.
Do not mint or replace authorization terms without explicit owner approval. The
persistence audit and database checks must run against a consistent owner-approved
DB copy.

**Backup caveat:** the entrypoint's default backup directory
`/data/sahayak-backups` is outside the `/data/sahayak` volume mount and therefore
**ephemeral on Railway**; `cloud_ops.py` rejects a backup destination inside the
live data root. Capture durable snapshots via volume file download or an
owner-approved external target; see `deploy/railway/rollback-plan.md`.

## Environment template

`deploy/railway/railway.env.example` lists every key with placeholder or empty values.
On the controlled trial, all required credentials are now configured: real
`TELEGRAM_BOT_TOKEN`, real numeric `OWNER_TELEGRAM_ID`, `MASTER_ENCRYPTION_KEY`,
`TOKEN_HARBOR_API_KEY`, distinct `SAHAYAK_BRIDGE_TOKEN` and
`SAHAYAK_WORKER_PROXY_TOKEN`, and `RAILWAY_TOKEN`. **A project/environment token
must be stored as `RAILWAY_TOKEN`**; `RAILWAY_API_TOKEN` is only for an
account/workspace token and caused `Unauthorized` when a project token was placed
there. Set exactly one. The approved ledger+marker pair, trial cap env vars,
`LLM_ALLOW_CLOUD=true`, explicit cloud model, approved app-side budget caps, and
`SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v5` are already staged. Keep
`QUEUE_BACKEND=inline`, `TELEGRAM_MODE=polling`, one replica,
`LLM_CLOUD_BASE_URL=http://127.0.0.1:8791/v1`, and `LLM_CLOUD_API_KEY` empty (the
supervisor injects the local bridge token into the app child). Provider access is
bounded by the rolling ledger. Entrypoint derives `SAHAYAK_TASK_BRIDGE_URL` from
`RAILWAY_PRIVATE_DOMAIN` when empty and requires the project/environment IDs
already listed in the template.

## Logging, monitoring, graceful shutdown, and resources

- **Logging/monitoring:** container logs capture app JSON logs (`LOG_JSON=true`,
  `LOG_LEVEL=INFO`), supervisor prefixed lines (`sahayak-railway-supervisor:`),
  bridge startup lines (`bridge up: rolling requests=...`, `bridge inference:`), and
  proxy lines (`[bridge-proxy]`). `runtime-status.json` refreshes about every 15s and
  can be read with `entrypoint.sh status` (`scripts/cloud_ops.py status`). Railway
  dashboard logs are the primary monitor; external alerting is not configured and
  Railway logging/monitoring features are unverified here. No HTTP healthcheck is
  configured because no HTTP server is exposed publicly.
- **Graceful shutdown:** `STOPSIGNAL SIGTERM`; entrypoint uses `exec` so SIGTERM
  reaches the supervisor. The supervisor catches SIGTERM/SIGINT, terminates children
  in reverse order (app, proxy, bridge), waits up to ~20s, then SIGKILLs; `apps.run_lite`
  has its own bounded 20s graceful shutdown (cancels loops, releases claims, disposes
  DB). Allow Railway a termination grace of at least 25-30s. `drainingSeconds` is not
  set in `railway.toml` because its exact type/behavior was not verified; one replica
  avoids overlap/double-writers.
- **Resources/cost:** at least two Python processes (bridge + Lite app; a third if
  proxy enabled), SQLite, and FastAPI/litellm dependencies fit within the Trial's
  1 GB RAM / 2 vCPU / 0.5 GB volume / 4 GB image limits only if watched closely.
  At published container rates, a minimal always-on service (0.25-0.5 vCPU, 0.5 GB
  RAM) plus 0.5 GB volume consumes roughly **$0.33-$0.50 per day** before Sandbox
  usage; the $5 Trial credit is finite. Sandboxes are billed at VM rates (2x
  container CPU/RAM) while running or waiting; destroy promptly. These are estimates
  from published rates, not a Railway quote; confirm live usage before provisioning,
  and note ongoing 24/7 operation beyond Trial needs an owner-approved paid plan.
  Outbound network only: Telegram Bot API, Token Harbor/litellm endpoint, optional
  R2/Beacon; no public ingress.

## Owner-only actions / decisions remaining

The trial service, volume, staging, approved rolling ledger, credentials, worker
proxy, and checkpoint v5 are in place; do not recreate infrastructure or increase
approved limits automatically. CLI browser OAuth (`npx @railway/cli login`) is
already done on this machine; never paste tokens into chat.

1. **Run the independent Telegram + laptop-off test:** the deployment is online.
   From the owner account, send a real message to `@SahayakCloudTestBot`, switch
   the laptop completely off, and confirm the reply on the phone. After the window,
   stop the service with `railway down --service sahaya-trial --yes`.
2. Optional: Beacon Host (`chk_...`) or Cloudflare R2 live publishing remains
   untested and requires separate owner approval; never print secret values.

## Remaining blockers and unverified items

1. **Laptop-off verification is still an owner action:** service-side chat, memory,
   research, artifacts, skills, scheduling and restart persistence are verified
   live; the physical laptop-off test cannot be executed by the agent.
2. **Backups are ephemeral with mount `/data/sahayak` only:**
   `/data/sahayak-backups` is outside the volume; capture snapshots by volume
   download or an owner-approved external target and verify restore before relying
   on rollback. Old 2026-12-16 accounting files are preserved on the volume and in
   `sahayak-backups/trial-authorization-20261216-final-archive/`.
3. **Termination grace:** `drainingSeconds` remains unset; allow at least 25-30s
   for the supervised SIGTERM shutdown. No-port polling was verified live.
4. **Live Beacon/Cloudflare operations unverified:** adapters and mocked recovery
   tests pass, but no real key, publish, or R2 operation was performed; optional
   and separately gated.
5. **Config-as-code deprecation deadline 2027-01-01 / pricing changes:** track
   Railway migration and recheck pricing/limits; rolling inference ledger usage is
   **$0.07689** of the $1 cap and ongoing 24/7 operation beyond Trial needs an owner-approved
   paid plan.
