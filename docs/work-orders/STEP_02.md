# STEP 02 / 10 — STEP-1 REMEDIATION + TELEGRAM CHAT MVP
# Project: "Sahayak" — Self-Learning Personal AI Agent

> READ THIS ENTIRE FILE BEFORE DOING ANYTHING. Execute autonomously, start to finish.
> Source of truth: PROJECT_PLAN.md. Conventions: AGENTS.md. Previous report: docs/STEP_01_REPORT.md.
> Operating Rules R1–R9 and the Sign-up Policy from STEP_01 still apply in full (summarised in §1).

---

## 0. MISSION

Part A: close every gap left by Step 1 so the foundation runs for real.
Part B: deliver a working Telegram chat bot: the owner sends a message, the bot answers in
Bengali via an LLM, everyone else is ignored, and every event is journaled durably.

Done means: the owner sends "হ্যালো" on Telegram and receives a Bengali reply. A message from
any other account gets no reply and creates an audit log entry.

**Not in this step:** tools, sandbox, planner/executor, approvals, long-term memory, skills,
WhatsApp, dashboard. Do not build them.

---

## 1. OPERATING RULES (SUMMARY)

| # | Rule |
|---|---|
| R1 | Do not ask the owner questions. Decide, record it under "Assumptions & Decisions", and continue. |
| R2 | If one item is blocked, mark it BLOCKED, use the documented fallback, and finish the rest. |
| R3 | Verify current library versions on PyPI before pinning. Never invent APIs. |
| R4 | Run every command listed here and record the real output. Never claim an unrun test passed. |
| R5 | No secrets in git. The Telegram token goes only in `.env`. Never print or log the token. |
| R6 | Stay in scope (§0). |
| R7 | Commit after each phase (Conventional Commits). |
| R10 | **Never bypass human verification** (CAPTCHA, SMS, email verification, fake identities). Anything that needs the owner goes under "Owner Actions Required". |

---

## 2. SUB-AGENTS

| Agent | Owns |
|---|---|
| ORCH | Plan, delegate, integrate, final report (A0, B9) |
| INFRA | Repo relocation, Python 3.12, Docker/Ollama install attempts, compose (A1–A3) |
| DB | Migration 0002, PK reconcile, live migration test (A4–A5) |
| WRK | arq worker, queue abstraction, process_event (A6, B5) |
| CHAN | UnifiedMessage, ChannelAdapter, TelegramAdapter, polling + webhook (B1–B3) |
| GW | Gateway, auth/allowlist, inbox, outbox (B3–B4, B7) |
| LLM | LiteLLM wrapper, FakeLLM, prompts, short-term memory (B6) |
| QA | Tests in every phase + final suite (B8) |
| REV | Acceptance checklist review (§5) |

Order:
`A0 → A1 → A2 → A3 → A4 → A5 → A6 → B1 → B2 → (B3 ∥ B6) → B4 → B5 → B7 → B8 → REVIEW → B9`

---

# PART A — STEP 1 REMEDIATION

### A0. Pre-flight (ORCH)
Read docs/STEP_01_REPORT.md. Record the environment:
```bash
python --version; uv --version; docker --version; docker compose version; ollama --version; git --version
```

### A1. Give the project its own repository (INFRA)
The project currently lives inside an unrelated repo ("TrueWest"). Fix this:
1. Move `sahayak/` to a standalone location outside the TrueWest repo, for example
   `%USERPROFILE%\projects\sahayak` (Windows) or `~/projects/sahayak`.
   Use copy-then-verify-then-delete. Make sure nothing in TrueWest is modified or committed.
2. In the new location run `git init -b main`, check `.gitignore` (it must contain `.env`, `.venv/`,
   caches, `*.egg-info/`, `data/`, `workspace/`), and make the first commit
   `chore: import step-01 foundation`.
3. Copy PROJECT_PLAN.md, STEP_01 and this file into `docs/work-orders/`.
4. Tag `step-01` on this commit. If a remote is already authenticated (`gh auth status`), create a
   private repo and push. Otherwise stay local and note it.

### A2. Python 3.12 (INFRA)
```bash
uv python install 3.12
uv venv --python 3.12 .venv
uv sync --all-groups        # or: uv pip install -e ".[dev]"
```
If uv is missing, install it (`pip install uv` or `winget install astral-sh.uv`).
Record that tests now run on 3.12. Keep 3.14 compatibility, but 3.12 is the target.

### A3. Docker & Ollama (INFRA) — try in this order, stop at the first success
1. Check `docker info`. If it works, done.
2. Windows: `winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements`.
   macOS: `brew install --cask docker`. Linux: the official convenience script or distro packages.
3. Docker Desktop needs a manual first launch, a license acceptance and possibly a reboot or WSL2 enable.
   If it is installed but `docker info` still fails, this is an **Owner Action**:
   "Open Docker Desktop once, accept the terms, wait for 'Engine running', restart the PC if asked."
4. Ollama (optional): `winget install -e --id Ollama.Ollama` (or the official installer for the OS).
   If that succeeds, run `ollama pull qwen3:4b`. First verify the tag exists and supports
   tool calling; if not, choose the closest current small instruct model (3–8B) with tool support and
   record it. If install fails, the system must still run with the FakeLLM (B6).
5. **Docker unavailable after all attempts** → continue in **LITE MODE** (defined below) and mark
   every Docker-dependent check BLOCKED with the reason.

**LITE MODE (fallback, also useful for dev):**
`DATABASE_URL=sqlite+aiosqlite:///./data/sahayak.db`, `QUEUE_BACKEND=inline`, no Redis.
The whole Telegram MVP must run end to end in lite mode with `python -m apps.run_lite` (B5).

### A4. Missing tables + PK reconcile (DB)
Create migration `0002_conversations_messages_settings` (never edit 0001):
```text
conversations: id UUID PK default gen_random_uuid(), user_id UUID FK users ON DELETE CASCADE,
               channel TEXT NOT NULL CHECK IN ('telegram','whatsapp','web'),
               chat_id TEXT NOT NULL, title TEXT NULL, created_at TIMESTAMPTZ default now(),
               last_message_at TIMESTAMPTZ NULL, UNIQUE(channel, chat_id)
messages:      id BIGINT identity PK, conversation_id UUID FK conversations ON DELETE CASCADE,
               direction TEXT NOT NULL CHECK IN ('in','out'),
               role TEXT NOT NULL CHECK IN ('user','assistant','system'),
               text TEXT NULL, content JSONB NOT NULL default '{}',
               event_id UUID FK events NULL, task_id TEXT FK tasks NULL,
               channel_message_id TEXT NULL, created_at TIMESTAMPTZ default now()
               INDEX (conversation_id, created_at DESC)
settings:      key TEXT PK, value JSONB NOT NULL, updated_at TIMESTAMPTZ default now()
```
Add an `outbox.conversation_id` nullable FK if it is useful; document it if you do.
PK reconcile: in the same migration, rename the auto-named PKs (`<table>_pkey`) to the naming
convention (`pk_<table>`) using `ALTER TABLE ... RENAME CONSTRAINT`, Postgres only (guard with a
dialect check). Downgrade reverses this.
Update the model test: it must now expect **22 tables**.

### A5. Live database verification (DB) — needs Docker, otherwise BLOCKED
```bash
docker compose up -d postgres redis
docker compose run --rm migrate            # or: alembic upgrade head with DATABASE_URL to localhost
docker compose exec postgres psql -U sahayak -d sahayak -c "\dt"
docker compose exec postgres psql -U sahayak -d sahayak -c "\di"
alembic downgrade base && alembic upgrade head
alembic check
```
Fix every error (especially the vector/HNSW DDL). In lite mode, at minimum verify that
`alembic upgrade head` works on SQLite, or that `Base.metadata.create_all` succeeds. Postgres-only
DDL must be dialect-guarded.

### A6. Real arq worker + queue abstraction (WRK)
- `core/queue.py`: a `JobQueue` protocol with `async enqueue(job_name: str, **kwargs) -> str` and
  two implementations:
  - `ArqQueue` (Redis, production)
  - `InlineQueue` (runs the registered coroutine via `asyncio.create_task` in the same process,
    with error logging; used in tests and LITE MODE)
  The implementation is selected by the new setting `queue_backend: Literal["arq","inline"] = "arq"`.
- `apps/worker/main.py`: a real `WorkerSettings` (`redis_settings`, `functions=[ping_job, process_event,
  dispatch_outbox]`, `cron_jobs=[heartbeat every minute, dispatch_outbox every 5s as a safety net]`,
  `on_startup`/`on_shutdown` that build a shared `ctx["deps"]` container: settings, DB sessionmaker,
  LLM client, adapters).
- Dependency pin note: arq requires `redis<6`. Keep it and document it in AGENTS.md.

Commit: `fix: step-01 remediation (repo, py3.12, tables, worker)`.

---

# PART B — TELEGRAM CHAT MVP

### B1. Dependencies & settings (ORCH/LLM)
Add (verify current versions first): `litellm`, `httpx` (already present). **Do not add a
Telegram SDK.** Call the Telegram Bot API directly with httpx (fewer dependencies, easy to mock).
New settings (+ `.env.example`, with comments):

| Setting | Default | Purpose |
|---|---|---|
| `telegram_mode` | `"polling"` | `polling` (no public URL needed) or `webhook` |
| `telegram_api_base` | `https://api.telegram.org` | overridable for tests |
| `public_base_url` | None | needed only for webhook mode |
| `queue_backend` | `"arq"` | `inline` for lite mode |
| `llm_mode` | `"auto"` | `local`/`cloud`/`auto`/`fake` |
| `llm_model_fast` | `"ollama/qwen3:4b"` | alias **fast** |
| `llm_model_smart` | `"ollama/qwen3:4b"` | alias **smart** (raise to 8B later if hardware allows) |
| `llm_model_cloud` | None | e.g. an OpenRouter free model id; used only if a key exists |
| `llm_timeout_seconds` | 60 | |
| `short_term_messages` | 20 | context window size |
| `bot_reply_language` | `"bn"` | |

Rule: if `llm_mode=auto` and neither Ollama nor a cloud key is reachable, fall back to `fake`
and log a warning once. The bot must never crash because no LLM is available.

### B2. UnifiedMessage contract (CHAN) — `core/channels/schema.py`
Pydantic v2 models exactly matching PROJECT_PLAN §3.4:
`Sender`, `Attachment(kind, file_id, mime_type, size, caption)`,
`UnifiedMessage(id, channel, channel_message_id, chat_id, sender, type, text, attachments,
reply_to, command, command_args, callback_data, received_at, raw)`,
`OutgoingMessage(text, parse_mode=None, buttons: list[list[Button]] | None, reply_to=None)`,
`Button(text, callback_data)`.
`type ∈ {text, command, callback, photo, document, voice, unsupported}`.
Command parsing: `/model@MyBot local` → `command="model"`, `command_args=["local"]`.
Rule: nothing under `core/agent` or `apps/worker` may import Telegram-specific code. Only the schema.

### B3. Telegram adapter + intake (CHAN + GW)
`core/channels/base.py`: the `ChannelAdapter` ABC from PROJECT_PLAN §4.4.1
(`verify`, `parse`, `send`, `edit`, `send_approval` stub, `send_typing`).

`core/channels/telegram.py`: `TelegramAdapter` using an `httpx.AsyncClient`:
- `parse()` handles `message` (text, photo, document, voice → attachments; other types →
  `unsupported`), `edited_message` (ignored), and `callback_query` (type callback; answer it with
  `answerCallbackQuery`).
- `send()` calls `sendMessage`. Split text longer than 4096 chars into multiple messages; never cut a
  word or a Bengali grapheme in half. Default to plain text (no parse_mode) to avoid formatting errors.
- `edit()` calls `editMessageText`. Treat "message is not modified" as success.
- `send_typing()` calls `sendChatAction typing`.
- Errors: 429 → respect `retry_after`. 5xx/network → raise a retryable error. 400/403 (for example the
  bot was blocked) → non-retryable; log it.
- Never log the full URL (it contains the token).

**Intake modes:**
1. **Polling (default)** — `apps/telegram_poller.py`: on start, call `deleteWebhook`, then loop
   `getUpdates(offset, timeout=30, allowed_updates=["message","callback_query"])`. Persist the
   last `update_id` in the `settings` table (`telegram.offset`) so a restart doesn't re-process updates.
   Every update goes through the **same** `Gateway.ingest()` used by the webhook. Use exponential
   backoff on errors. Run it as a compose service `telegram-poller` (only when `telegram_mode=polling`).
2. **Webhook** — `POST /webhooks/telegram`: verify the `X-Telegram-Bot-Api-Secret-Token` header
   (constant-time compare), then `Gateway.ingest()`, and return 200 within 1s. `scripts/set_webhook.py`
   registers `{public_base_url}/webhooks/telegram` with the secret. Document Cloudflare Tunnel usage
   in the README, but polling stays the default.

### B4. Gateway, auth, inbox (GW) — `core/gateway/`
`Gateway.ingest(channel, payload)`:
1. `adapter.parse(payload)` → UnifiedMessage. Parse errors → audit log, return.
2. **Allowlist** (`core/security/auth.py`): look up `channel_identities(channel, channel_user_id)`
   with `allowed=true`. Owner bootstrap: at startup, if `OWNER_TELEGRAM_ID` is set, upsert a user
   with role=owner plus the identity (idempotent). Unknown sender → no reply, `audit_logs` entry
   `auth.rejected` (store only the id and the first 50 chars), stop. Also rate-limit audit entries per
   unknown sender (max 1/min) so they can't flood the table.
3. **Idempotent insert** into `events` (`UNIQUE(channel, channel_message_id)`). For callbacks use
   `cb:<callback_query.id>`. Duplicate → return without enqueueing.
4. Upsert `conversations(channel, chat_id)`, insert an inbound `messages` row (direction in, role user).
5. `queue.enqueue("process_event", event_id=...)`.
Everything happens in one DB transaction, except the enqueue (do it after commit).

### B5. Worker: process_event (WRK)
Flow:
```text
load event → if status != pending: stop (idempotent)
→ route:
   command   → command handler (B5.1)
   callback  → reply "এই বোতামটি এখনো সক্রিয় নয়।" (approvals arrive in Step 5)
   text      → chat reply (B6)
   photo/document/voice/unsupported → "এই ধরনের ফাইল এখনো বুঝতে পারি না, শীঘ্রই পারব। আপাতত লিখে পাঠান।"
→ write reply into outbox (dedupe_key = f"reply:{event_id}") + outbound messages row
→ mark event processed (failed + error on exception, with a polite Bengali error reply)
→ trigger dispatch_outbox
```
Send `send_typing` before an LLM call.
**`apps/run_lite.py`**: a single-process runner for LITE MODE: create tables if missing, owner
bootstrap, InlineQueue, poller + outbox dispatcher loop, all in one asyncio process.

**B5.1 Commands** (replies in Bengali):

| Command | Behaviour |
|---|---|
| `/start` | Greeting + one-line description + "/help দেখুন" |
| `/help` | List of the commands available now |
| `/status` | Version, uptime, DB ok, queue backend, LLM mode + whether the active model is reachable, messages today |
| `/model local\|cloud\|auto\|fake` | Store in the `settings` table (`llm.mode`) and confirm; no argument → show current mode. Reject an unknown value politely. |
| `/reset` | Start a fresh context: store a `context_reset_at` timestamp on the conversation (do not delete history) |
| unknown | "এই কমান্ডটি চিনি না। /help দেখুন।" |

### B6. LLM layer & short-term memory (LLM)
`core/models/llm_router.py`:
- `LLMClient.complete(alias: Literal["fast","smart"], messages, *, max_tokens=800) -> LLMResult(text, model, input_tokens, output_tokens, latency_ms)`.
- Resolve the mode (settings table override > env). For `auto`, try local (Ollama health check cached
  for 60s) → cloud (only if a key is configured) → fake.
- Use LiteLLM with a timeout and a retry (2× on transient errors), then fall back to the next provider.
- `FakeLLM`: deterministic. It replies `"[fake] আপনি লিখেছেন: <text>"`. It is used in tests and when
  no LLM is available.
- Record token usage per day in `settings` (`usage.<date>`) for /status.

`prompts/chat_system.yaml` (versioned):
```yaml
version: 1
name: chat_system
template: |
  তুমি "সহায়ক" — {owner_name}-এর ব্যক্তিগত AI সহকারী।
  সবসময় বাংলায়, সংক্ষেপে, বন্ধুসুলভ ও স্পষ্টভাবে উত্তর দাও (ব্যবহারকারী অন্য ভাষা চাইলে সেটি)।
  তুমি এখনো কোনো কাজ (ফাইল, ওয়েব, ইমেইল) নিজে করতে পারো না — জিজ্ঞেস করলে সৎভাবে বলো যে এই ক্ষমতা শীঘ্রই আসছে।
  কোনো তথ্য না জানলে বানিয়ে বলবে না।
  বর্তমান সময়: {now} ({timezone})
```
Also prepend `prompts/constitution.txt` (from Step 1, read-only). Verify its SHA-256 at startup
against `prompts/constitution.sha256`; on mismatch refuse to start with a clear error.

`core/memory/short_term.py`: load the last `short_term_messages` messages of the conversation
after `context_reset_at`, oldest first, mapped to user/assistant roles. Trim by an approximate token
budget (chars/4 heuristic, max 6000 tokens). No summarisation yet (Step 6).

### B7. Outbox dispatcher (GW) — `core/gateway/outbox.py`
`dispatch_outbox()`: select pending rows with `next_try_at <= now()` (`FOR UPDATE SKIP LOCKED` on
Postgres), send through the adapter, mark `sent` and store `channel_message_id` on the messages
row. On a retryable error: `attempts+1`, backoff `min(2^attempts, 300)s`. After 6 attempts → `dead`
plus an error log. A non-retryable error → `dead` immediately. Dedupe: a unique `dedupe_key`
guarantees no double send.

### B8. Tests (QA) — all with mocked Telegram (httpx `MockTransport` or respx) and FakeLLM
Fixtures: `tests/fixtures/telegram/*.json` for text, command, command_with_botname, callback, photo,
document, voice, sticker (unsupported), edited_message, group message.

| Test | Asserts |
|---|---|
| parse each fixture | correct UnifiedMessage fields/type |
| command parsing | `/model@Bot local` → model + ["local"] |
| long message split | 10k-char Bengali text → multiple chunks each ≤ 4096, rejoined text equal |
| webhook bad secret | 401 standard error format; nothing stored |
| webhook good secret | 200, event stored, job enqueued |
| unknown sender | no outbox row, 1 audit log, second message within 1 min → still 1 audit log |
| duplicate update | one event, one reply |
| owner bootstrap | idempotent over 2 runs |
| process_event text | outbox reply contains FakeLLM output; messages in+out stored |
| each command | expected Bengali reply; `/model` persists |
| short-term memory | respects limit and `context_reset_at` |
| LLM fallback | local fails → fake used, warning logged once |
| outbox retry | 429 then 200 → sent once; 403 → dead immediately |
| poller offset | persisted; restart doesn't reprocess |
| constitution hash mismatch | startup raises |
| secrets | token never appears in any captured log line |
| integration (Docker) | real Postgres + Redis + arq: fake Telegram server → full round trip |
| lite e2e | run_lite with mocked Telegram → full round trip |

Coverage ≥ 80% for `core/channels`, `core/gateway`, `core/security/auth.py`, `core/models`,
`core/memory/short_term.py`, `apps/worker`.
Run: `make check`, plus `make test-int` when Docker is available.

### REVIEW (REV)
Go through the §5 checklist. Send failures back to the responsible agent and re-run.

### B9. Live smoke test, docs & report (ORCH)
1. If `TELEGRAM_BOT_TOKEN` and `OWNER_TELEGRAM_ID` are in `.env`:
   start (Docker: `docker compose up -d` incl. telegram-poller; or lite: `python -m apps.run_lite`),
   call `getMe` and record the bot username. You cannot send a message as the owner yourself, so
   list a smoke test for the owner under Owner Actions: "Send /start, then 'হ্যালো', then /status".
   Keep the bot running if the environment allows and say how to stop it.
2. If the token is missing: everything still has to pass with mocks. Add the owner instructions
   below under Owner Actions.
3. README: add "Telegram setup (polling — recommended)", "Lite mode", "Webhook mode (advanced)",
   and "Switching LLM".
4. AGENTS.md: add the queue abstraction, the "no Telegram code outside core/channels" rule,
   FakeLLM usage, and the arq/redis<6 pin.
5. Commit and tag `step-02`. Write `docs/STEP_02_REPORT.md` (template §6) and print it.

**Owner Action text to include if the token/ID are missing (copy verbatim):**
```text
1. Telegram → @BotFather → /newbot → name + username ending in "bot" → copy token.
2. Telegram → @userinfobot → /start → copy your numeric ID.
3. Put in .env:  TELEGRAM_BOT_TOKEN=...   OWNER_TELEGRAM_ID=...
4. Run: docker compose up -d   (or: python -m apps.run_lite)
5. In Telegram open your bot → send /start, then "হ্যালো", then /status.
```

---

## 3. DECISIONS ALREADY MADE (DO NOT RE-DEBATE)

| Topic | Decision |
|---|---|
| Telegram intake | Polling by default; webhook optional |
| Telegram client | Raw httpx, no SDK |
| Queue | arq + Redis in production; InlineQueue for tests and lite mode |
| LLM | LiteLLM; Ollama small model; cloud only with an existing key; FakeLLM fallback |
| Reply language | Bengali by default |
| Group chats | Ignored unless the sender is allowlisted (owner) — still no group features |

## 4. OUT OF SCOPE REMINDER
No tools, no web search, no task execution, no approvals, no vector memory, no WhatsApp.
If the owner asks the bot to *do* something, it politely says the ability is coming soon.

## 5. ACCEPTANCE CHECKLIST
```text
[ ] R1  Project in its own git repo outside TrueWest; TrueWest untouched; tag step-01 exists
[ ] R2  Tests run on Python 3.12
[ ] R3  Docker working, OR BLOCKED with the exact owner action recorded
[ ] R4  Migration 0002 adds conversations, messages, settings; 22 tables; PK names reconciled
[ ] R5  Live Postgres: upgrade/downgrade round-trip + alembic check clean (or BLOCKED)
[ ] R6  Real arq WorkerSettings; ping_job round trip; InlineQueue works
[ ] T1  UnifiedMessage matches §3.4; brain code imports no Telegram code
[ ] T2  Polling works with offset persistence; webhook verifies secret
[ ] T3  Owner gets an LLM (or fake) reply in Bengali; unknown senders ignored + audited (rate-limited)
[ ] T4  Duplicate updates produce exactly one reply
[ ] T5  /start /help /status /model /reset work
[ ] T6  Short-term context of last N messages used; /reset respected
[ ] T7  LLM fallback chain local → cloud → fake; bot never crashes without an LLM
[ ] T8  Outbox retry/backoff/dead + dedupe; long messages split correctly
[ ] T9  Constitution hash verified at startup
[ ] T10 Token never in logs or git (gitleaks clean)
[ ] T11 make check green; coverage ≥ 80% on listed modules; integration green or BLOCKED
[ ] T12 Lite mode end-to-end works with `python -m apps.run_lite`
[ ] T13 README/AGENTS.md updated; tag step-02; STEP_02_REPORT written
```

## 6. STEP REPORT TEMPLATE
```markdown
# STEP 02 REPORT — Remediation + Telegram Chat MVP
## 1. Summary (status: COMPLETE / PARTIAL / BLOCKED)
## 2. Environment (OS, Python, Docker yes/no, Ollama yes/no + model, repo path, remote)
## 3. Acceptance Checklist (ID | ✅/❌/BLOCKED | evidence)
## 4. Files Created/Changed (tree, depth 3)
## 5. How to Run (Docker mode AND Lite mode, exact commands)
## 6. Test Results (unit count, integration count/BLOCKED, coverage per module)
## 7. Pinned Versions (new/changed only)
## 8. Assumptions & Decisions
## 9. Deviations from PROJECT_PLAN.md
## 10. Known Issues / TODOs
## 11. Owner Actions Required (exact steps)
## 12. Live Smoke Test Result (getMe username, or "pending owner")
## 13. Notes for Step 3 (Tool Registry + Sandbox)
```

## 7. FINAL INSTRUCTION
Start with A0 now. Do not ask for confirmation. Finish every phase, run every check, fix what you
can, and end by printing the completed STEP 02 REPORT.
