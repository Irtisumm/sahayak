# STEP 02 REPORT — Remediation + Telegram Chat MVP

## 1. Summary — status: PARTIAL (Docker/Ollama/live-PG BLOCKED, everything else COMPLETE)

The Telegram chat MVP is implemented and fully green on LITE MODE (SQLite +
InlineQueue + FakeLLM): the owner's message is answered in Bengali (FakeLLM
fallback), unknown senders are ignored + audited (rate-limited), every event is
journalled durably, and the outbox retries/dead-letters. Docker-dependent work is
BLOCKED (no admin/elevation) and recorded as Owner Actions below.

## 2. Environment

- OS: Windows 10/11 (win32), Git Bash. Python: **3.12.16** (via uv) — only 3.14 was present initially.
- Docker: **no** (installer downloaded, needs UAC). Ollama: **no** (installer downloaded, daemon/PATH not verified).
- uv 0.13.14, git 2.51, gh authenticated as **Irtisumm** (repo scope; no `workflow` scope).
- Repo: local `C:\Users\ASUS OLED\projects\sahayak`; remote `https://github.com/Irtisumm/sahayak` (private).
- Live bot token valid — `getMe` → **`Amar_sahayak_bot`** (name "Sahayak").

## 3. Acceptance checklist

| ID | status | evidence |
|---|---|---|
| R1 | ✅ | own repo at ~/projects/sahayak, tag step-01, private remote pushed (TrueWest untouched) |
| R2 | ✅ | 46 tests pass on Python 3.12.16 |
| R3 | ❌ BLOCKED | Docker/Ollama need a UAC elevation + first launch (Owner Action) |
| R4 | ✅ | migration 0002 + 22 tables (conversations/messages/settings) + PK rename reconcile |
| R5 | ❌ BLOCKED | no Docker → live Postgres round-trip not run; SQLite create_all verified instead |
| R6 | ✅ | WorkerSettings (arq, ping/process_event/dispatch_outbox + cron); InlineQueue works in tests |
| T1 | ✅ | UnifiedMessage matches §3.4; brain code imports no Telegram code (only schema) |
| T2 | ✅ | polling offset persistence + webhook secret verify (unit-tested) |
| T3 | ✅ | owner gets Bengali FakeLLM reply; unknown senders ignored + audited rate-limited |
| T4 | ✅ | duplicate updates → exactly one event/reply |
| T5 | ✅ | /start /help /status /model /reset work |
| T6 | ✅ | last-N context + context_reset_at (/reset) respected |
| T7 | ✅ | local→cloud→fake fallback; never crashes without an LLM |
| T8 | ✅ | outbox backoff/dead + dedupe; >4096 messages split on word boundaries |
| T9 | ✅ | constitution SHA-256 verified at startup (line-ending normalised) |
| T10 | ✅ | token only in gitignored `.env`; never in logs/errors (tested); gitleaks not installed (documented) |
| T11 | ✅ | make check green (ruff+mypy+pytest); 80% coverage; integration **BLOCKED** (no Docker) |
| T12 | ✅ | `python -m apps.run_lite` boots cleanly; live message round-trip = pending owner |
| T13 | ✅ | README/AGENTS updated; tag step-02 (this commit); this report |

## 4. Files created/changed (depth 3)

```
apps/
  api/main.py            api/routes/webhooks.py
  worker/main.py         worker/handlers.py
  telegram_poller.py     run_lite.py
core/
  channels/ base.py schema.py telegram.py
  gateway/  gateway.py inbox.py outbox.py
  security/ auth.py constitution.py
  models/   llm_router.py
  memory/   short_term.py
  db/       models.py session.py settings.py
  queue.py  deps.py
migrations/versions/0002_conversations_messages_settings.py
prompts/  chat_system.yaml  constitution.sha256
scripts/  set_webhook.py
tests/    conftest.py  test_{telegram,gateway,worker,outbox,security,models}.py
tests/fixtures/telegram/*.json (10 fixtures)
Makefile  .gitattributes  .env.example  README.md  AGENTS.md  pyproject.toml
docs/STEP_01_REPORT.md  docs/work-orders/{PROJECT_PLAN.md,STEP_02.md}
```

## 5. How to run

- Lite: `cp .env.example .env` (fill token + owner id) → `python -m apps.run_lite`
- Docker: `docker compose up -d postgres redis` → `alembic upgrade head` → `docker compose up -d`
- Check: `make check`

## 6. Test results

- `pytest`: **46 passed** (config, models, telegram parse/split/errors, gateway/webhook/auth, worker commands/short-term/fallback, outbox retry/dead, security).
- Coverage (target modules): **80%** — channels 82%, gateway 80–100%, worker/handlers 85%, schema 100%.
- `ruff check` clean · `ruff format --check` clean · `mypy` clean (88 files).

## 7. Pinned versions (new/changed)

litellm 1.113.2 · aiosqlite 0.22.1 · pytest-cov 7.1.0 · redis 5.3.1 (arq 0.28 caps `<6`) · Python 3.12.16 · uv 0.13.14.

## 8. Assumptions & decisions

- LITE MODE uses `Base.metadata.create_all` (Alembic stays Postgres-only); models made dialect-portable (generic Uuid, JSON/JSONB variant, Vector/JSON variant, INTEGER variant for surrogate bigint PKs — SQLite only auto-increments INTEGER PKs).
- `context_reset_at` added to `conversations` (required by `/reset`).
- `outbox.conversation_id` **not** added (outbox already has channel+chat_id; messages carry conversation_id).
- Timezone shown in `/status`/prompt = UTC (no tzdata on Windows); reply language Bengali.

## 9. Deviations from PROJECT_PLAN.md

- GitHub Actions replaced by a `Makefile` (`make check`) — the gh OAuth token lacks the `workflow` scope, so it cannot push `.github/workflows/`. Re-enable after `gh auth refresh -s workflow`.
- `messages.id` uses `BIGSERIAL` (auto-increment) rather than the literal `GENERATED … AS IDENTITY` — functionally equivalent.
- CHECK constraints added for documented enum value-sets (statuses/kinds/types).

## 10. Known issues / TODOs

- Live Postgres migration round-trip + arq-vs-Redis integration not run (no Docker) — `make test-int` pending.
- Ollama model (`qwen3:4b`) not pulled/verified.
- PK-name reconcile only code-reviewed, not executed against live Postgres.
- Starlette `httpx` TestClient deprecation warning (harmless).

## 11. Owner actions required

**Docker / Ollama (optional):**
Open Docker Desktop once, accept the terms, wait for "Engine running", restart the PC if asked. Then `docker compose up -d` and (optionally) `ollama pull qwen3:4b`.

**Live bot round trip (needs you):**
1. Telegram → @BotFather already done (token configured as **`Amar_sahayak_bot`**).
2. Run `python -m apps.run_lite` (or `docker compose up -d`).
3. In Telegram open **Amar_sahayak_bot** → send `/start`, then `হ্যালো`, then `/status`.

## 12. Live smoke test result

`getMe` succeeded against api.telegram.org → username **`Amar_sahayak_bot`**, `is_bot: true`. (`python -m apps.run_lite` also boots cleanly and creates the SQLite DB + bootstraps the owner.)

## 13. Notes for Step 3 (Tool Registry + Sandbox)

- Add real tools to `core/tools/registry.py` + `core/sandbox/runner.py`, wire them into `process_event` routing (currently chat-only).
- Task execution will need the `tasks`/`task_steps` state machine — already in the schema.
- Keep Docker/sandbox work BLOCKED-safe: lite mode must remain runnable without Docker.