# AGENTS.md — Sahayak

Guidance for AI agents working in this repository. The authoritative spec is
`PROJECT_PLAN.md`; where it conflicts with this file, follow it and flag the
conflict.

## Hard rules

1. **Follow the contracts.** `UnifiedMessage` (3.4), the API error format (4.5.3),
   the DB schema (6.3), and the `SKILL.md` format (4.4.10) are the source of
   truth. Do not change a field name/shape without also updating the migration
   and tests.
2. **Safety (Section 8) is not optional.** Approval gate, owner allowlist, and
   sandbox are enforced in code, not just in prompts. High-risk actions always
   require owner approval; `forbidden` actions are always rejected.
3. **Do not add out-of-scope work (2.3).** No training an LLM, no multi-tenant
   SaaS, no editing core code from within the agent, no financial actions
   without approval.
4. **Do not commit secrets.** Only `.env.example` (placeholders) ships. The
   `secrets` table / env vars hold real credentials.
5. **Phase-gate.** Complete a roadmap phase's "Done" criteria before starting
   the next. When an Open Question (12.3) blocks you, state your assumption and
   proceed with the simplest safe option — don't silently invent scope.

## Conventions

- **Python 3.12, fully typed.** `ruff check`, `ruff format`, and `mypy` must be
  clean; every module ships with tests (`pytest`). pytest-asyncio is in `auto`
  mode.
- **Config** lives in `core/config.py` (pydantic-settings) and mirrors
  `.env.example` 1:1 — add a new env var in both places.
- **Logging** is structlog JSON with a `trace_id` bound by
  `apps/api/middleware.py`. Always log through `structlog.get_logger(...)`.
- **Database models** live in `core/db/models.py` (one module, sectioned). The
  rolling/HNSW/DESC/partial indexes from 6.4 are created in
  `migrations/versions/0001_initial.py` and must be kept in sync by hand.
- **Migrations** are async and read the URL from Settings
  (`alembic revision --autogenerate` when a real DB is available).
- **Import layout:** top-level `apps.*` and `core.*` packages. Channels and the
  LLM live behind interfaces (`core/channels/base.py`, `core/models/llm_router.py`)
  so providers can be swapped.

## Decisions recorded (Step 1)

- Queue = **Redis + arq** (Open Question Q5 resolved as instructed).
- Section 6.1/6.2 mention `conversations`, `messages`, `settings` but 6.3 gives
  them no DDL; they are **not** created yet (deferred for a later phase).
- Documented enum values (task status, memory type, …) are enforced with CHECK
  constraints even where 6.3 lists them only as comments.