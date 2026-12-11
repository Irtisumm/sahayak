# Sahayak

A **self-learning personal AI agent** that takes instructions over Telegram /
WhatsApp, plans and executes digital tasks with tools, learns reusable
**skills** from demonstrations, and improves itself through reflection — all
behind an owner approval gate and running on free / open-source components.

Current status: **Step 2 — Telegram chat MVP**. The owner can talk to the bot in
Bengali via an LLM (with a deterministic FakeLLM fallback); everyone else is
ignored and audited; every event is journaled durably.

Full specification: `docs/work-orders/PROJECT_PLAN.md` (source of truth).

## Prerequisites

- Python **3.12+** (target 3.12; also runs on 3.13/3.14)
- Docker + Docker Compose — only for the full Postgres/pgvector + Redis + arq
  stack. **Not required for LITE MODE.**

## Telegram setup (polling — recommended)

1. Talk to `@BotFather` → `/newbot` → copy the token.
2. Get your numeric id from `@userinfobot`.
3. Put them in `.env`:

   ```
   TELEGRAM_BOT_TOKEN=<token>
   OWNER_TELEGRAM_ID=<your numeric id>
   TELEGRAM_MODE=polling
   ```

4. Run (see below) and message the bot `/start`, then `হ্যালো`, then `/status`.

## Install

```bash
python -m venv .venv
source .venv/Scripts/activate      # Windows Git Bash (no .venv/bin on Windows)
pip install -e ".[dev]"
cp .env.example .env               # then fill in real values
```

## Lite mode (no Docker/Redis/Ollama)

Runs everything in one process on SQLite with an in-process queue, polling
Telegram, and the FakeLLM fallback (or a real LLM if reachable):

```bash
python -m apps.run_lite
```

## Docker mode

```bash
docker compose up -d postgres redis   # add `ollama` for a local model
alembic upgrade head
docker compose up -d                  # api + worker + telegram-poller
```

## Switching the LLM

- Config: `LLM_MODE=auto|local|cloud|fake` in `.env` (defaults `auto`).
- At runtime, message the bot: `/model local|cloud|auto|fake` (persisted in the
  `settings` table). `auto` tries local Ollama → cloud (only with an API key) →
  fake. Local model ids: `LLM_MODEL_FAST` / `LLM_MODEL_SMART`.

## Webhook mode (advanced)

Set `TELEGRAM_MODE=webhook`, `PUBLIC_BASE_URL=https://your-host`
(expose it via Cloudflare Tunnel), `TELEGRAM_WEBHOOK_SECRET=…`, then:

```bash
python scripts/set_webhook.py
```

`POST /webhooks/telegram` verifies the secret (constant-time) and replies 200
within 1s; polling stays the default.

## API

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Liveness |
| `GET /ready`  | Readiness (DB + Redis; 503 when not ready) |
| `POST /webhooks/telegram` | Webhook intake (webhook mode) |
| `GET /docs`   | OpenAPI UI |

## Test / lint / typecheck

```bash
make check        # ruff check + mypy + pytest
make test-int     # integration tests (requires Docker)
pytest --cov=core --cov=apps --cov-report=term-missing
```

## Project layout

```
apps/            # entrypoints: api, worker (arq), telegram_poller, run_lite
core/            # channels, gateway, agent, tools, memory, db, models, queue, …
migrations/      # Alembic (async; Postgres-only)
prompts/         # chat_system.yaml + read-only constitution (+ .sha256)
skills_repo/     # git-versioned skill library (Phase 5+)
tests/           # unit tests + telegram fixtures
```

See `AGENTS.md` for the conventions agents must follow.