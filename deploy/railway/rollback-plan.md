# Railway Rollback Plan — Sahayak Lite Service

Status: **prepared, not executed or tested**. Owner-only actions. No Railway
login/API call, deploy, credential use, commit, or push was performed by packaging.
This plan does not replace `docs/phase06/operations.md`; it covers the Railway
service/volume/container specifics.

## Scope and persistent state

Persistent state exists only under the Railway volume mounted at `/data/sahayak`:

- `/data/sahayak/sahayak.db` — SQLite owner database
- `/data/sahayak/state/authorization/rolling_authorization_20261218.json` and
  matching `rolling_authorization_20261218.auth.json` — active rolling
  authorization ledger + marker (300 requests / 10M input / 500k output / $1 /
  24h; never mint, regenerate, or rewrite during rollback)
- `/data/sahayak/state/llm_budget_state_20261218.json` — active app-side rolling
  budget state
- `/data/sahayak/state/authorization/daily_budget.json`,
  `daily_budget.auth.json`, and `/data/sahayak/state/llm_budget_state.json` —
  historical 2026-12-16 accounting records, preserved unchanged (copy archived
  locally at `sahayak-backups/trial-authorization-20261216-final-archive/`)
- `/data/sahayak/agent-tasks`, `/data/sahayak/hermes-skills`
- `/data/sahayak/runtime-status.json`, `/data/sahayak/sahayak.lock`

Container image, env vars, and `railway.toml` are not persistent state and are
replaced on each deployment.

## Backup limitation on Railway

`entrypoint.sh backup` calls `scripts/cloud_ops.py backup`, whose default backup
parent is `/data/sahayak-backups` (sibling of `/data/sahayak`). Because the Railway
volume is mounted at `/data/sahayak`, that default directory is **ephemeral** and
is lost on redeploy/restart. `cloud_ops.py` rejects a backup destination inside the
live data root, so do not set `SAHAYAK_BACKUP_DIR=/data/sahayak/...`.

Before any risky deploy/change, the owner must capture a durable snapshot outside
this container, for example by downloading the volume files with the Railway CLI
volume file download command (lead-verified that upload/download commands exist in
`npx @railway/cli` v5.88.0; check its help output for exact syntax) while writes are
quiesced, or by using an owner-approved external backup target that satisfies `cloud_ops.py`'s rule: the backup destination
must be outside the live data root. Verify the snapshot's `sahayak.db` and JSON
files are readable and record the image/deployment identifier being rolled back to.
Never delete the volume as a rollback shortcut.

## Verified snapshots (2026-12-18)

- Original local production bot:
  `sahayak-backups/production-bot-20261218/backup-20261218T135525Z-0ed6e64d`
  (47 files, SQLite `integrity_check=ok`, 0 foreign-key violations, disposable
  restore rehearsal OK).
- Live Railway trial:
  `sahayak-backups/railway-trial-backup-20261218T135638Z-c647280a.tar`
  (910 KB, SHA-256
  `da59df0941d2b66a8b6396e52a8e262a8da954ec24bc95e8feb501e32911629e`,
  76 files, SQLite `integrity_check=ok`, disposable restore rehearsal OK).

No production cutover was performed; these are rollback/migration
preparation snapshots only.

## Rollback triggers (owner decision)

- Entrypoint fails closed on ledger/marker, persistence audit, or lock preflight.
- Supervisor exits repeatedly (bridge cannot reach Token Harbor, proxy token/listen
  error, or app crash loop) and Railway `ALWAYS` restarts do not stabilize.
- New image/env/config causes Telegram outage, unexpected spend against the rolling
  ledger, or DB/state corruption symptoms.

## Procedure (owner only)

1. **Stop writes:** pause/stop the Railway service from the dashboard (or deploy only
   when idle). Keep single replica only; never scale up.
2. **Preserve evidence:** copy current Railway logs and `/data/sahayak` files if
   possible; never overwrite the authorization marker/ledger.
3. **Choose rollback path:**
   - **Preferred — redeploy last-known-good:** in the Railway dashboard (or owner
     CLI) redeploy the previous working deployment/image, or run
     `npx @railway/cli up --detach --json` from the last-known-good checkout with its
     previous env/toml values. Revert `railway.toml`/env changes together with code.
   - **Data rollback:** only if state is corrupt, stop the service, restore the
     pre-change `sahayak.db` (and required state JSON) into `/data/sahayak` on the
     volume from the verified snapshot, preserving ownership/readability for UID
     10001. Leave ledger/marker unchanged unless the owner explicitly restores their
     pre-change snapshot.
4. **Start single replica:** ensure `SAHAYAK_BRIDGE_ENABLED` matches the chosen
   image (bridge enabled requires ledger+marker) and mount is still `/data/sahayak`.
5. **Verify:** logs show `bridge up`, `sahayak-railway-supervisor` child startup and
   `lite.started`; `apps.persistence_audit` passes on restart; `entrypoint.sh status`
   reports runtime-status fresh; Telegram polling responds; only one replica/lock
   holder; monitor trial credit.
6. **Record outcome:** note deployment ID, reason, snapshot used, and any follow-up
   owner actions. Do not commit real secrets or automate destructive volume deletion.

## What cannot be verified locally

- Railway dashboard/CLI redeploy and rollback behavior, termination grace period, and
  volume file command syntax were not exercised here (CLI absent/unauthenticated).
- Volume ownership for UID 10001 and permissions of uploaded ledger/marker files are
  unverified until the owner tests them on the real service.
