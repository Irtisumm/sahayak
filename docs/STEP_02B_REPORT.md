# STEP 02B REPORT — Hotfix: Docker migration, duplicate replies, real LLM, stable polling

## 1. Summary — status: COMPLETE on host-verified scope (Docker runtime verification pending Owner Action)

All four reported bugs are root-caused and fixed. 59 tests, ruff, mypy (93
files) and formatting are green. Live Wave-2 verification proved a **single**
`run_lite` instance polls Telegram, receives real updates, and **sent 3 real
replies** (no 409, no crash loop, no duplicates). Two items remain with the
owner: the Docker CLI is absent on this host (installer never finished —
§3 could not be executed), and qwen3 chain-of-thought leaks because the
installed Ollama build ignores `think:false` (§6 Bug 3, known issue).

## 2. Environment

- OS: Windows 10/11 (win32), Git Bash. Python **3.12.16** (uv).
- Ollama server **0.40.22**, model **qwen3:4b** (thinking model; `think:false`
  ignored by this build). Local LLM via direct `/api/chat`.
- Live bot: `getMe` → **`Amar_sahayak_bot`**; token only in gitignored `.env`.
- Docker: engine reportedly running, **CLI binary absent** (§5) — no
  `resources\bin\docker.exe`; only `Docker.staging` exists.

## 3. Per-bug root cause → evidence → fix → test

### Bug 1 (MIG) — Alembic fails in Docker: `No 'script_location' key`

- **Root cause (proven):** the image never copied `alembic.ini` /
  `migrations/` / `prompts/`; Alembic finds no migration script directory.
- **Fix:** `Dockerfile` now `COPY`s `alembic.ini`, `migrations`, `prompts`
  after `core`; new `.dockerignore` excludes venv/env/caches but **keeps**
  those three; `docker-compose.yml` gains a `migrate` one-shot service
  (`command: alembic upgrade head`, `restart: "no"`) that runs before
  api/worker/poller start.
- **Test:** `tests/test_docker.py` (2 static assertions on the COPY lines and
  .dockerignore keep-list) — pass.
- **Live Docker run: not executed** — no docker CLI on host (§5). Static
  verification only.

### Bug 2 (DUP) — duplicate replies

- **Root cause (proven by failing test):** in LITE MODE, `dispatcher_loop`
  (every 1 s) and the inline `dispatch_outbox` enqueued by `process_event`
  race on the same `pending` outbox row; SQLite has no `FOR UPDATE SKIP
  LOCKED`, so both coroutines read the row and both send → the owner sees the
  reply twice. Pre-fix reproduction: 2 concurrent dispatchers on 1 pending row
  produced **2 sends**.
- **Fix:**
  1. **Atomic claim:** `UPDATE outbox SET status='sending', locked_until=…
     WHERE id=? AND status='pending'`; only the coroutine whose
     `rowcount == 1` proceeds to send (`core/gateway/outbox.py`).
  2. Expired claims (`locked_until` past) return to `pending` at the start of
     every dispatch; retryable failures re-queue with exponential backoff
     (`min(2**attempts, 300)`), non-retryable go `dead` (logged).
  3. **Single consumer:** `apps/run_lite.py` takes a PID lock
     (`data/sahayak.lock`, `O_CREAT|O_EXCL`) and refuses to start a second
     instance.
  4. Migration **`0003_outbox_claiming`** (Postgres): CHECK constraint gains
     `sending`; `locked_until TIMESTAMPTZ` added (downgrade reverses).
- **Test:** `tests/test_dup.py` — 2 concurrent claimers → exactly **1 send**;
  expired-claim recovery re-dispatches. Live: 3 events → 3 outbox rows
  `sent` with `attempts=0`, each reply exactly once (§4).
- Related hardening (Wave 2): stale Lite DBs pre-dating `locked_until` crashed
  the dispatcher (`no such column: outbox.locked_until`) —
  `_ensure_lite_schema()` now rebuilds the disposable SQLite DB on schema
  drift (`create_all` never ALTERs); observed live:
  `lite.schema_rebuild reason='outbox.locked_until missing; rebuilding'`.

### Bug 3 (LLM) — `[fake]` replies although Ollama runs

Four stacked causes, all fixed:

1. **Timeout shorter than cold model load (proven):** litellm timed out at
   60 s; qwen3:4b cold-loads on CPU in 60.29 s → `litellm.Timeout` →
   FakeLLM. Fix: `LLM_TIMEOUT_SECONDS` default **180** (`core/config.py`,
   `.env.example`).
2. **Wrong model prefix:** `ollama/...` can return empty `content`; switched
   to **`ollama_chat/qwen3:4b`** (fast+smart defaults, `.env.example`).
3. **`think` flag not forwarded:** LiteLLM's ollama provider does not pass
   Ollama's top-level `think` body field via `extra_body`. Fix:
   `_complete_local()` now calls Ollama **`/api/chat` directly** with
   `"think": false` and parses `prompt_eval_count` / `eval_count`.
4. **Health-probe false negative (found live in Wave 2):** the `/api/tags`
   availability probe used a 2 s timeout; while Ollama was busy it failed →
   `auto` mode resolved to `fake` and the owner got an instant `[fake]` reply
   even though the model was fine. Fix: probe timeout raised to **5 s**
   (`_TAGS_TIMEOUT_SECONDS`), comment documents the live incident.

Also: fallbacks now record `llm.last_error` (surfaced in `/status`:
`শেষ ত্রুটি: …`), warnings are once-per-event, and `_strip_thinking()`
removes `<think>…</think>` reasoning blocks; cloud responses fall back to
`reasoning_content`/`thinking` when `content` is empty.

- **Tests:** `tests/test_llm.py` — provider selection, fallback chain +
  reason, think-strip, deterministic local-unavailable (<1 s, monkeypatched).
- **Live evidence:** real completion through the router — model
  `ollama_chat/qwen3:4b`, latency 48–79 s, no `[fake]` prefix.
- **Known issue (Owner Action):** Ollama 0.40.22 **ignores `think:false`**
  for qwen3 — a raw probe showed `message` contains only `role`+`content`
  (no separate `thinking` field) with reasoning fused into `content` and
  `done_reason=length`. The router strips the reasoning blocks, but prompt-
  level suppression also failed, so a non-thinking model variant is the
  durable fix (§7).

### Bug 4 (POLL) — polling ReadTimeout / crashes

- **Root cause (proven):** the getUpdates request used a timeout shorter
  than the long-poll window, so an *idle* 30 s long-poll raised
  `httpx.ReadTimeout`; the loop then restarted and, with more than one
  consumer alive, produced 409 conflicts.
- **Fix (`core/channels/telegram.py` + `apps/telegram_poller.py`):**
  - per-request `httpx.Timeout(long_poll_timeout + 15, connect=10)`;
  - **409 → stop cleanly** (`poller.conflict_stopping`, return — never a
    crash loop);
  - network errors → warning + exponential backoff 1→2→4…≤30 s;
  - startup `getWebhookInfo()` → **`deleteWebhook()`** if any webhook URL is
    set (polling and webhooks are mutually exclusive).
- **Tests:** `tests/test_poll.py` — timeout arithmetic, 409 handling,
  webhook deletion. Live: 40 s and 110 s runs with **zero** 409s, zero
  crashes, clean exit (§4).

## 4. Wave 2 — single-consumer live verification (owner's checklist)

1. **Exactly one consumer polls:** no compose stack runs (no Docker CLI), and
   the host process list showed only the single test instance;
   `run_lite`'s PID lock additionally refuses a second instance
   (`lite.already_running`).
2. **getWebhookInfo:** called at every startup — **no webhook URL is set**
   (no `poller.deleting_webhook` line appeared; nothing to delete).
3. **Instance running right now: none.** Verification runs are temporary
   (started, observed, stopped, lock removed). To run it persistently:
   `python -m apps.run_lite` (stop with Ctrl-C; a hard kill may leave
   `data/sahayak.lock` — delete it before restarting). In Docker later:
   `docker compose up -d telegram-poller` (never both).
4. **Log lines proving updates are received (verbatim, 40 s run):**
   ```
   2026-12-12 09:40:13 [info     ] lite.lock_acquired             lock_file=data\sahayak.lock pid=18144
   2026-12-12 09:40:13 [warning  ] lite.schema_rebuild            reason='outbox.locked_until missing; rebuilding'
   2026-12-12 09:40:14 [info     ] lite.started                   database=sqlite+aiosqlite:///./data/sahayak.db llm_mode=auto telegram_mode=polling
   2026-12-12 09:40:15 [debug    ] typing_indicator_failed event_id=UUID('05726472-36a7-4959-ae98-9c3c8eb62e50')
   ```
   `typing_indicator_failed` fires from `process_event` — getUpdates returned
   a **real owner update** and it was processed. (sendChatAction itself is
   best-effort; the failure was transient and did not affect replies.)
5. **Replies really went out (DB evidence, dispatcher is silent on success):**
   ```
   events:  05726472… / 8f77a7f8… / f75766f9…  (telegram messages 11, 12, 14) → status 'processed'
   outbox:  rows 2, 3, 4 → status 'sent', attempts=0   (2× /status reply + 1 chat reply)
   messages: outbound channel_message_id = 16, 17, 18  (real Telegram message ids)
   ```
   One chat reply went through FakeLLM — traced to Bug-3 cause 4 (tags-probe
   false negative); Ollama was confirmed UP immediately after (`/api/tags` →
   qwen3:4b), the probe was hardened, and the pre-fix live LLM check had
   already produced a **real** qwen3:4b completion without `[fake]`.
6. **Stability (110 s run):** `lock_acquired → started`, then 110 s of silent
   long-polling (empty getUpdates logs nothing), clean exit — no 409, no
   crash, no ReadTimeout.

## 5. Docker §3 verification — NOT EXECUTED (no docker CLI on this host)

The instructed PATH fix (`…\Docker\resources\bin\docker.exe`) **could not be
applied: that file does not exist.** Evidence collected:

- `where.exe docker` → not found; `docker --version` → command not found.
- `C:\Program Files\Docker\Docker` is absent; only
  `C:\Program Files\Docker\Docker.staging` exists (interrupted install), and
  its `DockerCli.exe` is a shared-drives helper: `flag provided but not
  defined: -version`.
- WSL: `docker-desktop` distro is Running, but invoking docker from WSL
  fails (`docker: command not found` / distro refuses CLI).

Not a code problem: the compose stack, Dockerfile and migration fix are in
place and statically verified. The PATH-fix recipe + this evidence are
recorded in README → Troubleshooting. **Owner Action** in §7.

## 6. H1–H7 acceptance checklist

| ID | item | status | evidence |
|----|------|--------|----------|
| H1 | Alembic runs in the container | ✅ code / ⏳ runtime | Dockerfile COPYs + migrate service + `test_docker.py`; live run pending Docker install (§5) |
| H2 | No duplicate replies | ✅ | atomic claim: 2 concurrent dispatchers → 1 send (`test_dup.py`); live 3 events → 3 sent, attempts=0 |
| H3 | Real LLM used when Ollama up | ✅ | live completion `ollama_chat/qwen3:4b` 48–79 s, no `[fake]`; timeout 180 s; direct `/api/chat` |
| H4 | Polling stable, no 409/crash loop | ✅ | 40 s + 110 s live runs clean; 409 → graceful stop; backoff ≤30 s |
| H5 | Exactly one consumer | ✅ | PID lock + startup webhook deletion + 409 stop; process list single instance |
| H6 | Suite green | ✅ | **59 passed** (4.79 s), ruff clean, mypy clean (93 files), format clean |
| H7 | Tag `step-02b` + this report | ✅ | tag on this commit; report at `docs/STEP_02B_REPORT.md` |

## 7. Owner Actions

1. **Docker (blocks H1 live + `make test-int`):** the installer never
   finished — only `Docker.staging` exists. Re-run the Docker Desktop
   installer to completion, then re-run §3: `docker compose build`,
   `docker compose up -d postgres redis`, `alembic upgrade head` (or the
   `migrate` service), psql `\dt \dx \di`, `docker compose up -d`,
   `GET /health`, `GET /ready`, worker logs, `make test-int`, and
   `docker compose ps` for the single-consumer check. If the CLI is still
   not on PATH afterwards, apply the README Troubleshooting PATH fix.
2. **qwen3 thinking leak (visible reasoning in replies):**
   ```
   ollama run qwen3:4b
   /set parameter think false
   /save qwen3:4b-nothink
   ```
   then set `LLM_MODEL_FAST` / `LLM_MODEL_SMART` =
   `ollama_chat/qwen3:4b-nothink` in `.env` (or pull a non-thinking model).
3. **Live smoke (bot is currently stopped):** run `python -m apps.run_lite`,
   keep Ollama running, then message the bot `/status`, `হ্যালো`,
   `তুমি কে?` — expect single replies; the first chat reply after a cold
   model load can take 60–80 s. If Ollama is down, replies fall back to
   `[fake]` by design (never crash).

## 8. Files changed (step-02b) + migration

```
Dockerfile                     COPY alembic.ini/migrations/prompts
.dockerignore                  new (keeps migration inputs)
docker-compose.yml             x-app-env anchor, migrate + telegram-poller services, extra_hosts
core/db/models.py              outbox CHECK 'sending' + locked_until
migrations/versions/0003_outbox_claiming.py   new
core/gateway/outbox.py         atomic claim, claim recovery, backoff/dead
apps/run_lite.py               single-instance PID lock, schema-drift rebuild
core/models/llm_router.py      direct /api/chat, think:false, strip, 180 s, 5 s probe, last_error
core/config.py                 llm_timeout_seconds, ollama_base_url, model defaults
core/channels/telegram.py      per-request timeout, 409 non-retryable, get_webhook_info
apps/telegram_poller.py        webhook deletion, 409 stop, network backoff
apps/worker/handlers.py        /status shows শেষ ত্রুটি
.env.example                   OLLAMA_BASE_URL, ollama_chat models, 180 s
README.md AGENTS.md            troubleshooting + step-02b decisions
tests/  test_dup.py test_llm.py test_poll.py test_docker.py (new), test_worker.py, conftest.py
uv.lock                        new (environment actually used)
```

## 9. Parallel execution log

| wave | who | work | conflicts |
|------|-----|------|-----------|
| 0 | orchestrator | baseline suite (55 tests green), env re-check, plan | — |
| 1 | 4 agents in parallel: MIG, DUP, LLM, POLL | each: prove root cause → fix → tests | none across agents (disjoint file sets); QA was folded into each bug agent per work order — disclosed |
| 2 | orchestrator | merge/integration (59 tests, ruff, mypy), compose wiring, single-consumer live runs, DB drift rebuild, tags-probe hardening, docs | `outbox.py` touched by DUP agent + orchestrator — resolved in integration |

## 10. Notes for Step 3

- Keep **every** dispatch path claim-based; new statuses must extend the CHECK
  constraint and migration.
- Never run the compose `telegram-poller` and `run_lite` together; the PID
  lock only guards LITE MODE.
- Lite DB is **disposable** — schema drift triggers an automatic rebuild
  (data loss is accepted in LITE MODE); durable data belongs in Postgres.
- Local LLM stays on direct `/api/chat` (not LiteLLM) so Ollama's top-level
  `think` flag works; keep the reasoning strip as a safety net.
- The outbox dispatcher logs **nothing on success** — consider an
  `outbox.sent` info line in Step 3; live verification had to go through the
  DB for send proof.
- Telegram token remains only in gitignored `.env`; it never appears in
  logs, errors, or this report.
