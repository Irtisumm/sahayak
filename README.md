# Sahayak

A **self-learning personal AI agent** that takes instructions over Telegram /
WhatsApp, plans and executes digital tasks with tools, learns reusable
**skills** from demonstrations, and improves itself through reflection — all
behind an owner approval gate and running on free / open-source components.

This repository is at **Roadmap Phase 0 (Foundation)**. It contains the runnable
scaffold: configuration, database schema, API shell with health endpoints, and
the standard error contract. Agent behaviour lands in later phases.

Full specification: `PROJECT_PLAN.md` (source of truth).

## Prerequisites

- Python **3.12+** (developed against 3.12; also runs on 3.13/3.14)
- Docker + Docker Compose (for Postgres/pgvector, Redis, Ollama)

## Setup

```bash
# 1. Create and activate a virtualenv
python -m venv .venv
# Windows (Git Bash):  source .venv/Scripts/activate
# macOS/Linux:         source .venv/bin/activate

# 2. Install the project + dev tools
pip install -e ".[dev]"

# 3. Configure
cp .env.example .env   # then fill in real secrets

# 4. Start infrastructure
docker compose up -d postgres redis
#   (add `ollama` when you want a local model)

# 5. Apply migrations
alembic upgrade head
```

## Run

```bash
uvicorn apps.api.main:app --reload
```

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Liveness (always 200 when serving) |
| `GET /ready`  | Readiness (checks DB + Redis; 503 when not ready) |
| `GET /docs`   | OpenAPI UI |

## Test / lint / typecheck

```bash
pytest            # unit tests (config, health, error format)
ruff check .      # lint
ruff format .     # format (CI runs --check)
mypy .            # type check
```

## Project layout

```
apps/            # runnable entrypoints: FastAPI API, worker, (later) WhatsApp bridge
core/            # domain logic: channels, gateway, agent, tools, memory, db, ...
migrations/      # Alembic migrations (async, URL from Settings)
prompts/         # versioned system prompts + constitution (read-only)
skills_repo/     # git-versioned skill library (activated in Phase 5+)
tests/           # unit tests
```

See `AGENTS.md` for the conventions agents must follow in this repo.