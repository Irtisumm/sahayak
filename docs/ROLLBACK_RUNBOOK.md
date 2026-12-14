# Rollback runbook — authoritative procedure (supersedes prior references)

**Status**: procedure authoritative as of 2026-12-15. PostgreSQL physical
rehearsal **REHEARSED 2026-12-15** — evidence in
`C:\Users\ASUS OLED\projects\hermes-dev\rollback-rehearsal\` (see §5). The
SQLite path is fully rehearsed (Phase 01B + Phase 02 preparation).

This runbook supersedes:
- `docs/DEPLOYMENT_PHASE01B.md` §5 "Non-destructive rollback" (in-place
  restore over `data/sahayak.db`) — **superseded** (pointer added in that doc)
- `docs/PHASE02_DEPLOYMENT_PREP.md` §5 step 8 and "Rollback procedure
  (updated)" — **superseded for the restore procedure** (pointer added in that
  doc); the behavioural rehearsal evidence remains valid

## 1. Pre-deploy backup

### PostgreSQL (production runtime)

Verify the coordinates from the container env first (do not guess). Measured
2026-12-15: `POSTGRES_USER=sahayak`, `POSTGRES_DB=sahayak`.

```bash
# READ-ONLY against production; never restores over it
docker exec sahayak-postgres-1 sh -c 'echo "$POSTGRES_USER/$POSTGRES_DB"'
docker exec sahayak-postgres-1 pg_dump -U sahayak -d sahayak -Fc -f /tmp/pre-deploy.dump
docker cp sahayak-postgres-1:/tmp/pre-deploy.dump ./backups/pre-deploy.dump
docker exec sahayak-postgres-1 rm -f /tmp/pre-deploy.dump
```

Verify the dump: file size > 0, record the sha256, and `pg_restore --list`
enumerates the expected tables that exist in the dump. **Measured baseline
2026-12-15:** production was at `alembic_version=0003` with 23 tables, so the
dump contains `users`, `conversations`, `events`, `messages`, `outbox` and the
other revision-0003 tables; `user_prefs`, `forgotten_facts`, `memory_facts`,
`memory_episodes`, `memory_embeddings` are **not** in it. `pre-deploy.dump` =
50,394 bytes, sha256
`34b5da5263fcd54fd49286e7a12a7d95f095e0c6bf2b594f63b5113e4ddf6d42`.

### SQLite (LITE runtime)

```python
# online-backup API + integrity_check (as rehearsed in Phase 01B/02 prep)
import sqlite3
src = sqlite3.connect("sahayak.db")
dst = sqlite3.connect("backups/pre-deploy.db")
src.backup(dst); dst.close(); src.close()
check = sqlite3.connect("backups/pre-deploy.db")
assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
```

## 2. Migration forward path

1. Apply alembic migrations to head. Measured production baseline is revision
   `0003`, so `alembic upgrade head` applies `0004→0009` (including `0008`
   memory_facts/memory_episodes and `0009` memory_embeddings). The rehearsal
   rendered offline SQL for `0003:0009` and applied it to the throwaway:
   `alembic_version=0009`, 30 tables.
2. Behavioural rehearsal evidence: `docs/PHASE02_DEPLOYMENT_PREP.md`
   "Rollback procedure (updated)" item 3 (Phase 01B source vs Phase-02-migrated
   disposable DB — legacy fingerprints preserved; Phase-02-only facts
   unreadable after rollback — documented).

## 3. Restore-back policy

- **Never automatic.** Restore only on explicit owner instruction.
- Restore target: a disposable copy FIRST (never prod directly): restore the
  pre-deploy dump into a throwaway container/DB, run the verification in §4,
  and only then promote the verified copy.
- **Restore into a clean target: drop and recreate the database (or use a
  fresh container/DB), then `pg_restore`.** Do **not** use
  `pg_restore --clean --if-exists` over a migrated DB — measured 2026-12-15 it
  exits 1 (`cannot drop constraint pk_users ... fk_user_prefs_user_id_users /
  fk_memory_facts_user_id_users ... depends on it`) and leaves the target at
  `0009`, 30 tables, all post-0003 tables still present. Clean-target commands:

```bash
# throwaway container (image is local; resource-capped, no network)
docker volume create sahayak-rollback-test-data
docker run -d --name sahayak-rollback-test --network none --memory 512m \
  --cpus 1 --pids-limit 256 -e POSTGRES_USER=sahayak -e POSTGRES_DB=sahayak \
  -e POSTGRES_PASSWORD=<throwaway-secret> \
  -v sahayak-rollback-test-data:/var/lib/postgresql/data pgvector/pgvector:pg16
docker exec sahayak-rollback-test pg_isready -U sahayak -d sahayak

# clean target (drop/recreate DB, or use a fresh container/DB)
docker exec sahayak-rollback-test psql -U sahayak -d postgres -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE sahayak;" -c "CREATE DATABASE sahayak OWNER sahayak;"
docker cp ./backups/pre-deploy.dump sahayak-rollback-test:/tmp/pre-deploy.dump
docker exec sahayak-rollback-test pg_restore -U sahayak -d sahayak --exit-on-error /tmp/pre-deploy.dump
docker exec sahayak-rollback-test rm -f /tmp/pre-deploy.dump
```

- Phase-02-only rows (`memory_facts`/`memory_episodes`/`memory_embeddings`) are
  **absent** from a pre-0008 dump and therefore absent after restoring one
  (measured: revision `0003`, 23 tables; also absent at `0003` are the
  Phase-01B tables `user_prefs`, `forgotten_facts`, `memory_chunks`,
  `procedural_skills`). On the SQLite path they remain in the file but are
  **unreadable** by the Phase 01B schema after a rollback — documented and
  expected; they are not lost (the columns/tables remain in the file) but are
  invisible to the old code.

## 4. Post-restore verification

| Check | Command | Expect |
|---|---|---|
| Integrity | `PRAGMA integrity_check` / `pg_restore --list` + `pg_tables` count | ok / dump tables enumerated and restored (23 tables at measured 0003 baseline) |
| Revision | `psql -Atc "SELECT version_num FROM alembic_version"` | matches the pre-deploy dump (`0003` measured) |
| Memory fingerprints | row counts of memory_facts/memory_episodes/user_prefs/forgotten_facts | match the backup manifest (measured: tables absent at 0003; legacy rows 0) |
| Inbox/outbox consistency | `outbox_sent == messages_out`; `outbox_pending == 0` | consistent (measured `0|0|0`) |
| Restart durability | restart the throwaway container, re-query; optional canary row | restored schema + rows persist |
| Clean-target rollback | drop/recreate DB, restore same dump | pre-deploy state returns (0003, 23 tables, no post-0003 tables) |

## 5. Rehearsal status

| Path | Status |
|---|---|
| SQLite backup + integrity | **REHEARSED** (Phase 01B / Phase 02 prep) |
| SQLite restore-back | **REHEARSED** (Phase 02 prep, behavioural) |
| PostgreSQL pg_dump | **REHEARSED 2026-12-15** — dump verified, see evidence table |
| PostgreSQL restore + verify | **REHEARSED 2026-12-15** — 3 clean restores, counts verified |
| PostgreSQL rollback drill | **REHEARSED 2026-12-15** — 0009 → same dump → 0003 |
| PostgreSQL restart durability | **REHEARSED 2026-12-15** — restart ×2, data persisted |

### PostgreSQL rehearsal evidence — 2026-12-15

Evidence directory: `C:\Users\ASUS OLED\projects\hermes-dev\rollback-rehearsal\`
(`pre-deploy.dump`, `pg_restore_list.txt`, `verify_initial.txt`,
`forward_migration.txt`, `rollback_drill.txt`, `restart_durability.txt`,
`clean_restore_test.txt`, `migration_0003_to_0009.sql`).

| Step | Command | Result |
|---|---|---|
| 1. Coordinates | `docker exec sahayak-postgres-1 sh -c 'echo "$POSTGRES_USER/$POSTGRES_DB"'` | `sahayak/sahayak` |
| 2. Read-only dump | `docker exec sahayak-postgres-1 pg_dump -U sahayak -d sahayak -Fc -f /tmp/pre-deploy.dump` then `docker cp` | exit 0; 50,394 bytes; sha256 `34b5da52…d6d42`; prod container stayed Up (healthy), no restart |
| 2b. Dump verify | `pg_restore --list pre-deploy.dump` | 23 TABLE + 23 TABLE DATA entries; legacy tables + `alembic_version` present; no memory/user_prefs/forgotten tables |
| 3. Throwaway restore | `docker run --name sahayak-rollback-test --network none --memory 512m --cpus 1 --pids-limit 256 … pgvector/pgvector:pg16`; `pg_restore --exit-on-error` | exit 0; 23 tables, 41 indexes, 68 constraints; `alembic_version=0003`; all row counts 0 |
| 4. Rollback drill | offline `alembic upgrade 0003:0009 --sql` applied → `0009`/30 tables; `DROP DATABASE` + `CREATE DATABASE`; `pg_restore --exit-on-error` same dump | exit 0; `alembic_version=0003`, 23 tables; all 7 post-0003 tables absent; legacy tables intact; fingerprint `c7b40ac9…7ab9a` |
| 5. Restart durability | `docker restart sahayak-rollback-test` (×2) + synthetic canary in `settings` | canary `survives-restart` persisted; `alembic_version=0003`; 23 tables; fingerprint unchanged; caps retained |
| 6. Cleanup | `docker rm -f sahayak-rollback-test`; `docker volume rm sahayak-rollback-test-data` | container + scratch volume removed; dump + logs retained |

Numbers:
- **Production baseline / restored dump:** `alembic_version=0003`; 23 tables.
  Row counts: `users=0 conversations=0 events=0 messages=0 outbox=0`, and all
  other present tables 0. **Absent (pre-0004/0008/0009):** `memory_facts`,
  `memory_episodes`, `memory_embeddings`, `user_prefs`, `forgotten_facts`,
  `memory_chunks`, `procedural_skills`. `events` has no
  `claim_token`/`claimed_at` (0007 not applied).
- **Inbox/outbox consistency:** `outbox_sent=0`, `messages_out=0`,
  `outbox_pending=0` (outbox total 0). FK orphan check on messages: 0.
- **Simulated forward state:** `alembic_version=0009`, 30 tables, all 7
  post-0003 tables present; schema fingerprint
  `a2a1fc98b2d8bd822292d1e453915783`.
- **Rollback-restored state:** `alembic_version=0003`, 23 tables, all 7
  post-0003 tables absent, legacy tables intact; schema fingerprint
  `c7b40ac9e95c491fc85dc39c7697ab9a` (reproduced by an independent third
  clean restore of the same dump).
- **Restart durability:** after two container restarts, `alembic_version=0003`,
  23 tables, fingerprint `c7b40ac9…7ab9a`, synthetic canary persisted. The
  prod dump itself carried 0 rows, so row-level durability of production data
  could not be exercised from it; the canary proves write+restart persistence.
- **Throwaway caps:** Memory=536870912 (512 MB), NanoCpus=1000000000 (1 CPU),
  NetworkMode=none, PidsLimit=256.
- **Negative test:** `pg_restore --clean --if-exists` over migrated DB failed
  exit 1 and left `0009`/30 tables (details in §3).

Prior blocker (Docker engine down mid-sprint) was resolved on 2026-12-15; no
open PostgreSQL rehearsal blocker.
