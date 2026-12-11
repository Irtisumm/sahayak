# STEP 01 REPORT — Foundation (Roadmap Phase 0)

> Regenerated from the Step 1 session (the original was printed to the
> conversation, not saved as a file). Status: **COMPLETE**.

## 1. Summary
Runnable foundation: config, DB schema (19 tables from PROJECT_PLAN.md 6.3),
Alembic migration (6.4 indexes), FastAPI app with `/health` + `/ready`, the
standard error contract (4.5.3), structlog JSON logging with trace-id middleware,
GitHub Actions CI, and passing unit tests.

## 2. Environment
- OS: Windows (win32), Git Bash.
- Python: 3.14.5 (only interpreter present; created a venv in-tree).
- Docker: not installed (hence live DB migration was deferred).
- Network/PyPI: reachable.

## 3. Verification results
- `pytest`: **12 passed**.
- `ruff check .`: **All checks passed**; `ruff format --check .`: clean (77 files).
- `mypy .`: **Success** (71 source files).
- Runtime: `core.db.models` imports cleanly (19 tables registered); migration 0001 compiles.

## 4. Pinned versions
fastapi 0.168.0 · uvicorn 0.56.0 · sqlalchemy 2.1.10 · asyncpg 0.32.0 ·
alembic 1.20.1 · pydantic 2.14.4 · pydantic-settings 2.16.4 · structlog 26.1.0 ·
arq 0.28.0 · redis 5.3.1 · pgvector 0.5.1 · pytest 9.2.0 · ruff 0.17.7 · mypy 2.4.1.

## 5. Assumptions & decisions
- Queue = Redis + arq (Q5 resolved as instructed). **arq 0.28 pins `redis<6`**, so
  redis-py is pinned `>=5.0,<6.0` (resolves 5.3.1), not the current 8.x line.
- DB scope: exactly the 19 tables that have DDL in 6.3. `conversations`,
  `messages`, `settings` (mentioned in 6.1/6.2) had no 6.3 DDL → deferred.
- Documented enum value-sets enforced with CHECK constraints.
- Descending/partial/HNSW/pgvector indexes implemented as raw SQL in the migration.
- Generic-500 test uses `TestClient(raise_server_exceptions=False)`.

## 6. Known issues / TODOs
- Live migration against real pgvector/Redis not run (no Docker).
- PKs auto-named by Postgres (`<table>_pkey`) vs model convention `pk_<table>` —
  needs a one-time reconcile (see Step 2 A4).
- Starlette `httpx` TestClient deprecation warning (harmless).
- `types-redis` resolved to the 4.6-era stubs.