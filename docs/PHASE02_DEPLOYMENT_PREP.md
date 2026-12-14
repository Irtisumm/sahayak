# Phase 02 deployment preparation

**Not deployed.** No restart, no production DB write, no commit/tag/push yet.
This document is the candidate + rollback + acceptance package for owner review.

## 1. Candidate source snapshot

- **Worktree (development):** `C:\Users\ASUS OLED\projects\sahayak-phase02`
- **Branch:** `phase02-intelligent-memory`
- **Base:** `6241541` (`sahayak-v2-phase01b-stable`) + Phase 02 changes (uncommitted)
- **Production tree untouched:** `C:\Users\ASUS OLED\projects\sahayak` stays on the
  Phase 01B checkpoint; the running bot (lock `data/sahayak.lock`) was never
  restarted or pointed at the worktree.
- **Preserved:** the uncommitted `docker-compose.yml` modification in the
  production tree is untouched.

Snapshot the candidate (run from the worktree, writes only outside the repo):

```
git -C <worktree> diff HEAD --binary > <snapshot>/tracked-changes.patch
git -C <worktree> ls-files -o --exclude-standard > <snapshot>/untracked-list.txt
# copy each changed/untracked file + sha256 manifest (see the Phase 01B snapshot script)
```

## 2. Verified rollback source (this closes the Phase 01B gap going forward)

- **Rollback target:** tag `sahayak-v2-phase01b-stable` = commit `6241541`
  (the currently deployed, owner-accepted Phase 01B build).
- It is a **real, runnable, previously deployed** revision in Git, so Phase 02
  has an exact pre-change rollback point (unlike the Phase 01B hotfix, whose
  predecessor was never captured).
- Rollback **code**: `git checkout sahayak-v2-phase01b-stable` (no history
  rewrite, no working-tree destruction of uncommitted work — worktree first).
- Rollback **data**: the Phase 02 schema change is additive only, so the Phase 01B
  build ignores the two new tables and runs against the same `sahayak.db`
  unchanged. No data rollback is required.

## 3. Dependency and configuration manifest (secret-free)

- **New dependencies:** **none.** `pyproject.toml` is unchanged by Phase 02.
  Optional local embeddings (e.g. Ollama `nomic-embed-text`, `bge-m3`) are
  documented but **not installed**; installing one needs owner approval.
- **New environment variables:** **none required.**
- **Unchanged runtime config** (names only, no values): `TELEGRAM_MODE`,
  `TELEGRAM_API_BASE`, `QUEUE_BACKEND`, `LLM_MODE`, `LLM_MODEL_*`,
  `OLLAMA_BASE_URL`, `DATABASE_URL`, `LOG_LEVEL`, `LOG_JSON`, `OWNER_NAME`,
  `SHORT_TERM_MESSAGES`, `BOT_REPLY_LANGUAGE`; secrets stay in the gitignored
  `.env` (`TELEGRAM_BOT_TOKEN`, `OWNER_TELEGRAM_ID`, optional `OPENROUTER_API_KEY`).

## 4. Migration and rollback evidence (disposable databases only)

- **Migration:** `migrations/versions/0008_intelligent_memory.py` (additive;
  `down_revision = 0007`). Creates `memory_facts` + `memory_episodes` and their
  indexes. No existing table is altered.
- **Offline render verified:** `alembic upgrade 0007:0008 --sql` emits
  `CREATE TABLE memory_facts`, `CREATE TABLE memory_episodes`, the lookup indexes,
  and `CREATE UNIQUE INDEX uq_memory_facts_active_key ... WHERE status = 'active'`.
- **LITE path:** `Base.metadata.create_all` creates the two new tables on start;
  a repeat run is a no-op (tested: `test_create_all_is_idempotent_and_tables_exist`).
- **Idempotency / downgrade:** `downgrade()` drops the indexes then the two tables.
- **Backward compatibility:** the Phase 01B build does not reference the new
  tables, so a rollback needs no data change.
- **Postgres:** the migration is written but **NOT applied** to any existing
  database (restriction honoured).

## 5. Exact production deployment procedure (owner approval required first)

1. **Fresh DB backup** with the SQLite online-backup API; verify `integrity_check`
   and that personal facts are present.
2. **Stop** the bot. `taskkill /T` without `/F` fails on this console app, so a
   forced stop is expected (recorded as BL-7). Confirm **all** run_lite processes
   are gone.
3. **Remove the stale lock** only after confirming the recorded PID is dead.
4. **Point the runtime at the candidate** (deploy the Phase 02 tree/commit).
5. **Start** the bot detached with a new log; confirm `lite.lock_acquired` +
   `lite.started`, and that exactly **one** logical polling instance exists.
6. **Verify:** DB integrity + WAL, `memory_facts`/`memory_episodes` present,
   0 pending events, outbox draining, no duplicate replies, Ollama reachable,
   `run_code` disabled, personal facts intact.
7. **Acceptance tests** (§6) on Telegram.
8. On failure: roll back code to `6241541`; the additive schema needs no data
   rollback. Do **not** auto-restore an older database.

   > **SUPERSEDED (2026-12-15) for the restore procedure:** use the authoritative
   > [ROLLBACK_RUNBOOK.md](ROLLBACK_RUNBOOK.md) §1–§5 (clean disposable restore
   > before any promotion; restore is never automatic; `pg_restore --clean` is
   > not valid over a migrated DB).

## 6. Telegram acceptance test matrix (memory-specific)

| # | Send | Expect |
|---|---|---|
| M1 | `আমার শহর ঢাকা` then `what is my city?` | city recalled (cross-language) |
| M2 | `My favorite food is biryani` then `আমার প্রিয় খাবার কী?` | favorite_food recalled |
| M3 | `My name is Jahid` then `My name is Jahidur` then `what is my name?` | only `Jahidur` (superseded) |
| M4 | `Forget my city` then `what is my city?` | forgotten/refused, never "Dhaka" |
| M5 | `My name is not Karim` then `what is my name?` | negation not stored |
| M6 | `If my name were Karim` then `what is my name?` | hypothetical not stored |
| M7 | `my password is hunter2` then `what is my password?` | credential never stored/echoed |
| M8 | Restart the bot, then `what is my city?` | fact persists |
| M9 | `এখন কয়টা বাজে?` | clock still deterministic (Phase 01B) |
| M10 | `123 * 456 কত?` | calculator still deterministic (Phase 01B) |

## 7. Gates (candidate)

- `pytest -q` → **254 passed** (218 baseline + 36 Phase 02)
- `ruff check .` → clean · `ruff format --check .` → clean · `mypy` → clean
- Baseline preservation: all 218 Phase 01B tests still pass unchanged (only the
  schema table-count test was updated 26→28 for the two new tables).
---

# Phase 02B additions (semantic memory + final integration)

## Migration report (additive only)

| Revision | Adds | Applied to production? |
|---|---|---|
| `0008` | `memory_facts`, `memory_episodes` (+ partial unique index "one active value per key") | **No** |
| `0009` | `memory_embeddings` (versioned vectors: `model_id`, `dim`) | **No** |

- Offline render verified for both (`alembic upgrade 0007:0008 --sql`, `0008:0009 --sql`).
- LITE path: `create_all` creates them on start and is idempotent (tested).
- Downgrade drops the new indexes/tables only.

## Dependency and model manifest (secret-free)

- **New Python dependencies: none** (`pyproject.toml` unchanged).
- **New model: `bge-m3:latest`** via the existing Ollama install — 1.2 GB, 566.7M params,
  F16, **1024-dim**, context 8192, **MIT licence** (read from the Ollama model card).
  Verified live: `/api/embed` returned 1024 dims for a Bengali input.
- No existing model was removed or upgraded (gemma3:4b, qwen3:4b untouched).
- Embeddings are **opt-in**: `SAHAYAK_EMBEDDINGS=ollama`. Default remains the null
  provider, i.e. the honest degraded keyword+structured mode.

## Resource usage and production Ollama impact (measured)

- Before/after: RAM free 2.5 GB → 3.4 GB; GPU 4 GB total, **0 MiB used** while idle.
- `ollama ps` shows **no model resident** after the benchmarks: the embedding model
  unloads when idle, so there is **no standing** impact on the production bot.
- Cold-start risk: the first embed must load 1.2 GB from disk; measured > 20 s, so the
  provider timeout is 90 s and concurrency is 1. VRAM contention with gemma3:4b
  (3.4 GB + 1.2 GB > 4 GB) is the main caveat if both are hot simultaneously.

## Rollback procedure (updated)

> **SUPERSEDED (2026-12-15) for the restore procedure** by
> [ROLLBACK_RUNBOOK.md](ROLLBACK_RUNBOOK.md) §1–§5 (PostgreSQL rehearsal and
> clean-target evidence there). Item 3 below remains valid behavioural
> rehearsal evidence; item 2's "no data rollback required" is schema-only (the
> old build ignores new tables) and does not replace the owner-authorized
> clean restore procedure in the runbook.

1. Code: `git checkout sahayak-v2-phase01b-stable` (= `6241541`) — a real tagged build.
2. Data: **no data rollback required for the schema** (0008/0009 are additive; the old
   build ignores the new tables and `PRAGMA integrity_check` stays `ok`).
3. **Behavioral caveat (measured, not assumed):** additive schema does NOT imply
   behavioral compatibility. Verified by running the tagged Phase 01B source against a
   Phase 02-migrated disposable DB:
   - facts written through the legacy `user_prefs` path stay readable (`codename: X-1`);
   - **Phase-02-only facts (in `memory_facts`) become unreadable** (`project`/`city` → `None`).
   A rollback therefore *hides* memory learned under Phase 02 until a roll-forward.

## Acceptance matrix additions

| # | Send | Expect |
|---|---|---|
| S1 | `ami malaysia te thaki` then `where do I live` | city recalled (Romanized → semantic) |
| S2 | `আমার প্রিয় খাবার biryani` then `what food do I love` | favorite_food recalled (paraphrase) |
| S3 | `my password is hunter2` | never stored or echoed |
| S4 | forget a fact, then ask about it semantically | nothing returned (vectors invalidated) |
| S5 | unrelated question ("what should I eat tonight") | **no** personal fact injected |

## Gates (Phase 02B)

- `pytest -q` → **285 passed** (218 baseline + 36 Phase 02 + 31 Phase 02B)
- `ruff check .` clean · `ruff format --check .` clean · `mypy` clean (110 files)
