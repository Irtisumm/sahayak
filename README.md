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

## Troubleshooting

### `docker` command not found (Windows)

If Docker Desktop's engine runs but the CLI is missing from your shell's PATH,
prepend its `resources/bin` folder and verify:

```bash
export PATH="/c/Program Files/Docker/Docker/resources/bin:$PATH"   # Git Bash
docker --version && docker compose version && docker info
```

If only `C:\Program Files\Docker\Docker.staging` exists (no
`resources\bin\docker.exe`), the installer never finished — re-run the Docker
Desktop installer to completion, then retry the PATH fix above.

### `Telegram API conflict (409)` / bot answers twice

Exactly **one** consumer may call `getUpdates`. In LITE MODE a
`data/sahayak.lock` PID lock refuses a second `run_lite`; in Docker only one
`telegram-poller` service must run (check with `docker compose ps`). If a
webhook was ever set, the poller deletes it at startup (polling and webhooks
are mutually exclusive). The outbox uses an atomic `pending → sending` claim,
so two dispatchers cannot double-send a reply.

### `no such column: outbox.locked_until` (LITE MODE)

`create_all` never ALTERs existing tables. If your Lite DB predates the
atomic-claim schema, `run_lite` now **rebuilds the disposable SQLite DB
automatically** (`lite.schema_rebuild` in the logs). Lite data is ephemeral;
for durable Postgres use `alembic upgrade head` (migration `0003`).

### `[fake]` replies although Ollama is running

`LLM_MODE=auto` probes Ollama (`GET /api/tags`) before each completion; if the
probe fails, FakeLLM answers. Keep Ollama running, and use
`LLM_MODEL_FAST/SMART = ollama_chat/gemma3:4b` (the `ollama_chat/` prefix —
plain `ollama/` can return empty content). Prefer **non-thinking** models on
CPU: thinking models (qwen3) spend minutes reasoning per reply. The first
reply after model load can take ~60–80 s (`LLM_TIMEOUT_SECONDS=180` covers
it); warm replies are fast.

### qwen3 answers contain chain-of-thought reasoning (fixed in code)

Ollama 0.40.22 is **broken for `think:false`** on qwen3: it fuses the English
reasoning into `message.content` *without* `<think>` tags, so nothing can
strip it (live bug 2026-12-12: the bot replied with full reasoning). With
`think:true` the same build behaves correctly — reasoning lands in a separate
`message.thinking` field and `content` stays clean. The router therefore
always requests `think:true` (plus +512 answer-token headroom, since thinking
counts against `num_predict`) and **discards the `thinking` field**;
`_strip_thinking` remains as a safety net. A model that rejects the flag
(e.g. gemma3, HTTP 400) is retried once without it. No Modelfile workaround
exists on this build (`PARAMETER think` is rejected; `/set nothink` needs a
TTY) — upgrading Ollama is optional, the code path is version-independent.