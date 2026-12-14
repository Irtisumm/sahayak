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
- **No Telegram code outside `core/channels/`.** Agent/gateway/worker code only
  sees `UnifiedMessage` from `core/channels/schema.py`; Telegram specifics live in
  `core/channels/telegram.py` (raw `httpx`, no SDK). The brain never imports it.
- **Queue** goes through `core/queue.py` (`JobQueue` protocol): `ArqQueue` (Redis,
  production) or `InlineQueue` (in-process, tests + LITE MODE). Never call arq
  directly outside `core/queue.py` and `apps/worker/main.py`.
- **LLM** goes through `core/models/llm_router.py` (`LLMClient`). `FakeLLM` is the
  deterministic fallback (`[fake] আপনি লিখেছেন: …`) and must be used in tests and
  whenever no real model is reachable — the bot must never crash without an LLM.
- **Dependency pin:** arq requires `redis<6` (its own range) → redis-py is pinned
  `>=5.0,<6.0`. Do not bump to redis 7/8 while arq 0.28 is in use.

## Decisions recorded (Step 1)

- Queue = **Redis + arq** (Open Question Q5 resolved as instructed).
- Section 6.1/6.2 mention `conversations`, `messages`, `settings` but 6.3 gives
  them no DDL; they are **not** created yet (deferred for a later phase).
- Documented enum values (task status, memory type, …) are enforced with CHECK
  constraints even where 6.3 lists them only as comments.

## Decisions recorded (Step 2)

- **Telegram intake = polling by default** (webhook optional); raw `httpx`, no SDK.
- **`conversations` / `messages` / `settings`** are now created (migration 0002)
  plus `context_reset_at` on `conversations` (for `/reset`). 22 tables total.
- **SQLite LITE MODE** via `python -m apps.run_lite` (no Docker/Redis/Ollama):
  `Base.metadata.create_all`, `InlineQueue`, `FakeLLM` fallback.
- **Models are dialect-portable** so `create_all` works on both SQLite and
  Postgres (generic `Uuid`, JSON/JSONB variant, `Vector`/JSON variant, INTEGER
  variant for surrogate bigint PKs). The Alembic migrations remain Postgres-only
  and hand-managed — keep them in sync with `core/db/models.py` by hand.
- Reply language defaults to Bengali; group chats are ignored unless sender is the
  allowlisted owner.

## Decisions recorded (Step 02b — hotfix)

- **Outbox dispatch is claim-based** (`pending → sending` via conditional
  `UPDATE`, `rowcount == 1` wins) because SQLite has no `FOR UPDATE SKIP
  LOCKED` and LITE MODE runs `dispatcher_loop` + inline enqueues concurrently.
  Expired `sending` rows (`locked_until`) return to `pending`; migration
  `0003` adds the status + column. Keep any new dispatch path claim-based.
- **Exactly one Telegram consumer**: LITE MODE takes a PID lock
  (`data/sahayak.lock`); the poller deletes any set webhook at startup and
  **stops** (not crashes) on 409. Never start `run_lite` and the compose
  `telegram-poller` together.
- **LITE MODE schema drift** → `_ensure_lite_schema` in `apps/run_lite.py`
  rebuilds the disposable SQLite DB when a model change isn't reflectable by
  `create_all` (Lite data is ephemeral; Alembic handles durable Postgres).
- **Local LLM = direct Ollama `/api/chat`** (not LiteLLM): the qwen3 `think`
  flag is top-level in the request body and LiteLLM does not forward it. Model
  ids use the `ollama_chat/` prefix; `LLM_TIMEOUT_SECONDS=180` (cold CPU load
  of qwen3:4b takes 60–80 s). The `/api/tags` health probe allows 5 s — a
  2 s probe produced live false "local unavailable" readings → `[fake]`.
- **qwen3 on Ollama 0.40.22: never send `think:false`** — it fuses untagged
  reasoning into `message.content` (live bug 2026-12-12: the bot replied with
  full English reasoning). The router always sends `think:true` (this build
  then separates reasoning into `message.thinking`), **discards that field**,
  and adds +512 answer-token headroom to `num_predict`; `_strip_thinking`
  stays as a safety net and a 400 ("does not support thinking") retries
  without the flag for non-thinking models. Keep this contract for any new
  local-model path.

## Multi-agent engineering protocol (standing instruction, Phase 01B)

The Lead Engineer (main session) coordinates sub-agents for Sahayak work:

- Discover ACTUAL available sub-agents before each phase; report real usage.
  Never fabricate delegation - if dispatch fails (provider errors observed),
  fall back to sequential Lead execution and disclose it.
- Decompose work into file-disjoint workstreams with a task-to-file ownership
  matrix; shared files are edited sequentially by the Lead.
- Every delegation specifies: task ID, objective, allowed files, prohibited
  modifications, deliverables, tests, and reporting format.
- Independent verification (QA) is delegated to a different agent than the
  implementer whenever the agent infrastructure is available.
- Time budgets are planning targets, not permission to skip tests/security.
- Delegation never expands authorization: no deploy/restart/commit/push/
  production-DB changes/migrations without explicit owner approval.

Apply to every future phase alongside the hard rules above.

## Permanent engineering policy (standing instruction, Phase 01B closure)

Applies to all future work. These principles do NOT authorize an immediate
refactor — they constrain how changes are made, not a mandate to rewrite.

### Architecture

- Modular, **provider-agnostic** design. LLM, memory, tool, cloud, communication
  and runtime integrations are **replaceable adapters** behind stable interfaces;
  no core logic may hard-depend on one vendor.
- Prefer **incremental extensibility**: add capability without unnecessary
  infrastructure changes (no new brokers/containers/services unless approved).
- **Backward compatibility** for existing memory and skills: schema and data
  changes must migrate safely and must not lose personal facts.
- Cloud integrations (e.g. Cloudflare) are **optional** and off by default.
- **Free-first** provider evaluation; any paid provider needs a configurable
  cost limit and explicit owner approval.

### Process

- Independent review whenever an independent agent is available; when it is not,
  the Lead performs the verification and **discloses** that the sign-off was not
  independent.
- Sub-agent delegation carries clear task ownership, a time budget, and explicit
  acceptance criteria (see the multi-agent protocol above).
- **No unrestricted self-modification** and **no untrusted host execution**:
  `run_code` stays disabled; the tool policy stays deny-by-default.
- **No major infrastructure changes without owner approval** (databases, queues,
  hosts, network exposure, CI/CD, dependencies).

### Pre-deployment checklist (mandatory for every future deployment)

1. Versioned source checkpoint (a tagged, reproducible revision).
2. A **verified runnable snapshot of the previous build** kept aside for rollback.
3. Dependency and configuration manifest **without secrets**.
4. Fresh database backup taken immediately before the change, integrity-verified.
5. A verified rollback procedure that has been tested, not merely described.
6. Post-deployment acceptance tests defined in advance, run against the new build.

If any item cannot be satisfied, stop and report before deploying, and obtain
explicit owner acceptance of the residual risk.

## Framework-first, LLM-driven engineering policy (standing instruction)

Sahayak builds an intelligent personal agent ON TOP OF capable models and mature
agent frameworks. It does NOT recreate language understanding, reasoning or
general intelligence in custom Python rules.

### Order of preference

1. **Reuse first** - use an existing, verified capability.
2. **Integrate second** - add a new capability by integration/adapter.
3. **Extend only when necessary.**
4. **Build from scratch only when no suitable solution exists.**

### Division of responsibility

- **Capable models** interpret language: intent, multilingual meaning, entity and
  attribute interpretation, planning, and which memory operation the user meant.
- **Deterministic software** owns persistence, permissions, validation,
  execution, transactions, provenance, and safety.

### Hard constraints

- Do NOT compensate indefinitely for a weak model by expanding language-specific
  regex or alias tables. If the model is too weak for a task, that is a MODEL
  selection problem, not a reason to grow custom linguistics.
- Do NOT treat a model-generated claim as proof of execution or storage. Only a
  committed deterministic result may produce a success acknowledgement.
- Prefer provider-independent interfaces (model, memory, tools, runtime) so a
  provider can be swapped without touching core logic.
- Verify an existing framework capability before building an equivalent.
- Never sacrifice data integrity, security, or owner control for convenience:
  a stronger model does NOT remove database consistency requirements.
- Keep local-first options available without forcing every capability to depend
  on a small local model.

### Roadmap posture (hybrid)

Option C is adopted: keep Sahayak's own durable runtime, security and
memory-integrity core; use LLM-driven interpretation through the existing model
router under deterministic validation; evaluate Hermes Agent capabilities
(scheduling, skills, channel breadth) as bounded later integrations rather than
replacing the working gateway, event queue, outbox or memory store.

## Parallel subagent execution (verified 2026-12-14)

Subagents run only on model definitions whose `thoughtLevel` can be **disabled**.
The provider proxies reject converted thinking fields (`reasoning` /
`enable_thinking cannot be converted to another protocol`), so a thinking-enabled
subagent dies at launch. Verified working procedure:

1. Agent definitions live in `C:\Users\ASUS OLED\.zcode\agents\*.md`. Set
   `model` to a provider/model with a `disabled` reasoning level
   (e.g. `new-provider/deepseek-v4.1-flash:free`) and `thoughtLevel: disabled`.
   Models without a `disabled` level (GLM family) are incompatible in place.
2. Before relying on them, validate with ONE minimal probe task ("Reply with
   the single word OK"), then launch workstreams concurrently.
3. Give every subagent exclusive file ownership; the lead owns integration,
   regression gates and any file a subagent does not.
4. All external inference goes through ONE lead-owned process (the Sahayak Model
   Bridge) with ONE persisted `RequestBudget` ledger; subagents never hold
   provider keys and never create budgets.

Failure signatures seen: `reasoning cannot be converted to another protocol`
(GLM-family session model), `enable_thinking cannot be converted to another
protocol` (deepseek-free at `thoughtLevel: max`). Backups of the pre-fix agent
definitions: `C:\Users\ASUS OLED\.zcode\agents\backup-20261214\`.
