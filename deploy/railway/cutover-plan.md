# Railway Production Cutover Plan — Original Telegram Bot

Status: **prepared, not executed**. This plan moves the ORIGINAL local
production bot to Railway without changing the architecture, buying new
infrastructure, or touching the trial bot's synthetic state.

## Preconditions (all already verified)

1. Original production DB copy passes the deployed Phase 6 persistence audit:
   - 29 required tables present
   - `integrity_check=ok`
   - 0 foreign-key violations
   - `startup_safe=true`
2. Original personal state is preserved in the verified backup:
   - 12 memory facts
   - 6 user preferences
   - 137 memory chunks
   - 2 memory episodes
   - 1 conversation / 20 messages
   - 0 schedules, 0 skills (nothing to migrate in those tables)
3. Original and trial persistent records have **zero overlap** (users, events,
   outbox dedupe keys, memory facts, preferences, conversations, messages).
4. The rolling AI budget ledger and marker remain unchanged:
   - 169 / 300 requests
   - 2,207,090 / 10,000,000 input tokens
   - 82,165 / 500,000 output tokens
   - $0.076894 / $1.00
   - `rolling_window_seconds=86400`
   - `expires_epoch=None`
   - `exhausted=false`
5. Exact deployed source and worker configuration are archived:
   - `sahayak-backups/phase06-cloud-source-20261218-v5.tar.gz`
   - `sahayak-backups/phase06-source-20261218.tar.gz`
   - Railway checkpoint `sahaya-hermes-worker-v5` (v1-v4 preserved)

## Cutover procedure (owner-approved execution only)

1. **Freeze the local original bot.**
   - Stop the local `python -m apps.run_lite` process (Ctrl+C or the systemd
     unit if one is installed).
   - Confirm `data/sahayak.lock` is released and no local Telegram poller
     remains.
2. **Create the production Railway service** (recommended) or repurpose the
   existing trial service after preserving its state:
   - Use the same project/environment.
   - Deploy from `deploy/railway/prepare_staging.py` staging output.
   - Keep exactly **one replica**.
   - Mount a dedicated production volume at `/data/sahayak`.
3. **Load the original production state.**
   - Upload the verified original-bot backup into the production volume.
   - Preserve the exact original `sahayak.db`, memory, preferences,
     conversation history, and any schedules/skills if they later exist.
   - Do **not** merge trial data into the production DB.
4. **Set production-only environment variables** (never commit or print them):
   - `TELEGRAM_BOT_TOKEN` = the ORIGINAL bot token
   - `OWNER_TELEGRAM_ID` = the ORIGINAL owner Telegram ID
   - `MASTER_ENCRYPTION_KEY`, `TOKEN_HARBOR_API_KEY`, bridge/proxy tokens,
     and the rolling authorization ledger/marker pair exactly as on the trial
   - `QUEUE_BACKEND=inline`
   - `TELEGRAM_MODE=polling`
   - `SAHAYAK_SANDBOX_CHECKPOINT=sahaya-hermes-worker-v5`
5. **Start exactly one poller.**
   - Start the Railway service with a single replica.
   - The service must acquire `/data/sahayak/sahayak.lock` before polling.
   - Confirm logs show `lite.lock_acquired`, `lite.started`, `scheduler.started`,
     and `bridge up`.
   - Confirm no 409 Telegram conflict and no second poller anywhere.
6. **Verify the cutover.**
   - Send one real Telegram message from the owner account.
   - Confirm a real Token Harbor reply and normal outbox delivery.
   - Confirm memory recall still returns original facts/preferences.
   - Confirm no trial user IDs or synthetic memories appear in the production DB.
7. **Record the cutover evidence.**
   - Save logs, deployment ID, DB checksum, and the owner's confirmation.
   - Keep the trial service stopped or removed only after the production
     service is verified.

## Rollback procedure

1. Stop the Railway production service immediately (`railway down --service
   <production-service> --yes`).
2. Restart the local original bot (`python -m apps.run_lite`).
3. If the production DB was modified, restore the verified original-bot backup:
   `sahayak-backups/production-bot-20261218/backup-20261218T135525Z-0ed6e64d`.
4. Confirm exactly one local poller and one Telegram reply.
5. Keep the Railway trial service and checkpoint v5 untouched for future
   retries.

## Single-poller guarantee

- Local Lite mode uses `data/sahayak.lock` to refuse a second `run_lite`.
- Railway uses the same POSIX lock on `/data/sahayak/sahayak.lock`.
- Telegram polling and webhooks are mutually exclusive; the poller deletes any
  webhook at startup.
- The outbox uses an atomic `pending → sending` claim, so duplicate dispatchers
  cannot double-send.

## Estimated downtime

- Planned cutover: **5–10 minutes** (local stop, volume upload, service start,
  one verification message).
- Rollback: **2–5 minutes**.

## Result (2026-12-18/19)

Cutover completed successfully on Railway service `sahaya-prod`:

- Original bot identity preserved: `@Amar_sahayak_bot`
- One replica / one active poller; no webhook; trial runtime stopped
- Original DB restored exactly: 20 messages, 12 memory facts, 6 preferences,
  137 chunks, 2 episodes, 0 schedules, 0 skills
- Trial data absent from production memory
- Rolling budget preserved: 174/300 requests, 2,236,979/10,000,000 input,
  83,528/500,000 output, $0.077968/$1; app guard 14/300; no reset
- Live verification passed: normal chat, memory recall, Token Harbor inference,
  and one real file-producing task (`cutover_check.txt`) delivered via Telegram
- Helper scripts and `*_spec.json` excluded from Telegram delivery
- Backups preserved:
  - `sahayak-backups/production-bot-cutover-20261218/backup-20261218T145316Z-63bf7299`
  - `sahayak-backups/railway-trial-backup-20261218T135638Z-c647280a.tar`
- Estimated downtime: ~7 minutes total cutover downtime

## Monthly operating cost (measured, 2026-12-18)

- Actual project burn: **~$1.22/month**.
- Resource-metric upper bound: **~$2.58/month**.
- Railway Trial credit: **$5**.
- Trial credit duration at current burn:
  - **~70 days** workspace-wide (conservative)
  - **~122 days** project-only
- After trial credit is exhausted, continuity requires the Railway Hobby plan
  ($5/month, includes $5 of usage). Volume data is deleted 30 days after plan
  expiry if no paid plan is active.
