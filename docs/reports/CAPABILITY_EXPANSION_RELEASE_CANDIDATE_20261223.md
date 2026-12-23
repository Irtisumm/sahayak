# Sahayak Capability Expansion — Release Candidate Report (Provider Vertical Slice)

Date: 2026-12-23
Status: **verified working tree; immutable candidate commit created after the final test run; not deployed**
Source checkout: `C:\Users\ASUS OLED\projects\sahayak-phase06`
Branch: `phase06-cloud-deployment`
Base commit: `e90eccd5dc46f6f7ea4d7b5990f3d91c58d7bf8c`
Production deployment baseline previously reported: `b2eba148-8228-4e95-bc0d-7c26f001efea` (this report does not re-query Railway)

## 1. Executive summary

This iteration completed ONE vertical workflow: owner-managed AI provider configuration through
Telegram and the real runtime routing path, with a controlled Provider A → Provider B end-to-end
fixture test. The prior sprint's foundations are reused (encrypted vault, provider registry &
persistence, hash-bound approval, budget adapter, natural-language parsing, capability context);
no duplicate registry, router, approval store, or budget was added.

What now executes in code and is verified in tests:

1. Owner asks "What AI provider and model are you currently using?" → trusted answer from the
   persisted selection/provider registry (with a warning if `llm.mode` overrides it), otherwise a
   truthful legacy route/model answer.
2. Owner says "I want to configure and use a different OpenAI-compatible AI provider." → the
   assistant explains the minimal secure onboarding steps and states that nothing was changed.
3. Credential onboarding is **operator-assisted, not Telegram-native**: the owner/operator runs
   `scripts/sahayak_secret.py store` in a protected terminal; the credential is encrypted into the
   vault and never sent through chat, logs, prompts, approvals, or exceptions. Telegram accepts only
   a `vault://`/`secret://` reference. If a raw credential is nevertheless sent in chat, inbound
   persistence redacts credential-shaped assignments before storing the journal/message row, so the
   rejected value cannot reappear in later prompt history.
4. Owner-only `/provider` commands register a candidate (inactive, metadata + vault reference only),
   run a synthetic probe, create a hash/version-bound approval, consume exactly that approval,
   activate atomically (previous active becomes fallback), select the active provider, list, clear or
   disable. Raw credentials are rejected in chat; unknown pricing fails closed.
5. The real direct-chat path (Telegram handler → `chat_with_tools` → `LLMClient` → persisted
   `owner:<uuid>:llm.active_provider` → `ProviderRuntime` → OpenAI-compatible HTTP adapter) now
   consults the approved active selection when mode is default/`auto`. Explicit `/model cloud|local|fake`
   remains an owner override and is reported as such. `/provider use` sets `llm.mode=auto`.
6. Every provider inference reserves and reconciles against the existing shared rolling
   `RequestBudget` (the same ledger used by the legacy route); failure consumes the request slot and
   never silently falls back or retries to another provider.

The controlled end-to-end test (`tests/test_provider_ab_workflow.py`) proves Provider A initially
serving chat, registration/validation/approval/selection of Provider B through the Telegram command
handler, denial of unauthorized activation, routing of the next eligible inference to B, restart
persistence on a file-backed SQLite DB, failure without silent switch, authorized rollback to A,
both model paths in the persisted budget ledger, and absence of either synthetic credential in
replies, stored message/approval/audit records, ciphertext, logs, and budget artifacts.

This remains **not** a live-provider or production verification. No real provider was activated, no
third-party provider was contacted, no production provider was switched, and no deployment occurred.

## 2. Ten-specialist workstream results

Ten specialist slots were used across the sprint; several early tasks ran against the wrong nested
`.zcode` workspace, were discarded, and were either re-run in the authoritative phase06 worktree or
completed by the lead. No results are fabricated for stopped/stalled slots.

| # | Specialist | Actual result in this iteration |
|---|---|---|
| 1 | Provider Registry / Lifecycle | `core/models/provider_registry.py`, `provider_repository.py`, `provider_runtime.py`; 40 focused tests. Registry used by admin factory and commands. |
| 2 | Secure Credential Onboarding | Vault (`core/security/crypto.py`) + operator CLI (`scripts/sahayak_secret.py`) fixed for purpose `llm_provider`, bare ID storage, `secret://` display refs, purpose-aware list/rotate/revoke; credential CLI tests pass. |
| 3 | LLM Router / Token Harbor Bridge | `core/models/llm_router.py` consults persisted active selection in auto/default mode; no fallback/retry; same `RequestBudget`; route tests pass. Hermes worker bridge remains a separate static Token Harbor route (see remaining prerequisites). |
| 4 | Telegram Administration | `apps/provider_commands.py` + dispatch in `apps/worker/handlers.py` implement owner-only `/provider` surface (status/list/help/add/validate/activate/approve/reject/use/clear/disable); E2E drives it through real simulated Telegram updates. |
| 5 | Owner Authorization & Persistent Permissions | Existing hash/version-bound approval (`apps/capability_admin.py`) enforces owner identity, one-time consumption, TTL, stale-hash rejection, cross-actor denial. `core/security/capability_grants.py` remains tested but is not needed for this workflow because each activation already has explicit owner approval and selection is inspectable/clearable. |
| 6 | Configuration Activation & Atomic Switching | CAS version check + serialized activation transaction + single-active partial unique index; prior active becomes `fallback`; activation probe runs outside the transaction. Restart/rollback tests pass. |
| 7 | Budget / Provider Compatibility | Approved catalog derives from `core.api_budget.PRICES`; `ProviderRuntime` requires exact model/price parity, checks context/output bounds, reserves before send, reconciles with reservation ID, no retry/fallback. E2E asserts both model paths in ledger. |
| 8 | Failure Recovery / Rollback / Persistence | B failure returns safe failure reply, consumes request slot, keeps selection B with no silent A fallback; owner re-activates A via fresh approval and selects it; selection/provider state survives restart. |
| 9 | Worker Compatibility / Production Packaging | No change to worker checkpoint, sandbox model, Hermes bridge or Railway service; staging still packages apps/core/scripts/migrations; `cryptography` in lock. New files are under already-staged directories. |
| 10 | Independent E2E QA / Security | Controlled Provider A/B test added; focused security review performed; adversarial tests cover raw credential rejection, unknown pricing fail-closed, unauthorized approval consumption, credential leakage checks, budget accounting, restart and rollback. |

## 3. Operational provider management workflow (Telegram)

1. Owner asks for the current provider/model, or expresses intent to configure a different
   OpenAI-compatible provider. (Natural-language handler; no mutation.)
2. Protected operator terminal (owner-authorized, outside chat):
   `python scripts/sahayak_secret.py store --owner <owner-uuid> --label <label>`
   → hidden prompt → AES-GCM vault row with purpose `llm_provider`; output contains metadata only.
3. `/provider add name=<name> provider_type=custom base_url=https://<host>/v1 model=<model> secret_ref=vault://<id>`
   → validates metadata, endpoint policy, approved pricing; registers `registered` (inactive).
4. `/provider validate <id>` → synthetic probe with fixed non-sensitive prompt → `validated`/`unhealthy`.
5. `/provider activate <id>` → persists hash/version-bound approval, returns `approval_id` and config hash prefix.
6. `/provider approve <approval_id>` → re-probes, atomically activates (`active`), previous active → `fallback`;
   `/provider reject <approval_id>` leaves it inactive.
7. `/provider use <id>` → persists `owner:<uuid>:llm.active_provider` and sets `llm.mode=auto`; next
   eligible direct-conversation inference uses it.
8. `/provider clear` removes selection; `/provider disable <id>` disables a non-active provider;
   `/provider list` shows safe metadata only.

### Routing trace (implemented)

- Telegram text → `apps/worker/handlers.py::_route` → `_chat_reply` → `chat_with_tools(deps.llm, ...)`.
- `core/models/llm_router.py::LLMClient.complete` reads `mode_override`; when `None`/`auto`, asks
  `core.deps._ProviderSelector.load_active_selection()` for the persisted owner setting.
- `_complete_provider_route` resolves owner, loads matching active+validated LLM record, resolves the
  secret from the owner-scoped vault, and calls `ProviderRuntime.complete` with the shared
  `deps.provider_budget`.
- Open-compatible HTTP adapter sends `{base_url}/chat/completions` with the provider model and usage.
- On provider failure: `ProviderRuntimeError` → `LLMUnavailable`; handler returns its safe fallback
  notice; no retry, no fallback provider.

### Routing paths NOT yet honoring dynamic selection (explicit limitation)

- **Hermes worker / bridge path**: `apps/hermes_integration.py` uses the loopback Sahayak Model
  Bridge (`sahayak-qwen37-flash`); Hermes worker tasks use `TASK_MODEL = "sahayak-qwen37-flash"`.
  That static Token Harbor route is a separate credential boundary and does **not** consult the
  new active-provider selection. Extending `core/model_bridge.py` (vault access + model alias
  mapping + worker protocol checks) is a concrete follow-up prerequisite; it was not rebuilt here.
- Explicit `/model local|cloud|fake` overrides selection; the status reply warns when an override is
  active. `/provider use` switches mode to `auto`.

## 4. Controlled Provider A → B evidence (`tests/test_provider_ab_workflow.py`)

Fixture: two `httpx.MockTransport` OpenAI-compatible endpoints with distinguishable replies,
request logs, synthetic credentials stored through `scripts/sahayak_secret.py`, an injected
approved endpoint validator and a shared rolling budget ledger on a temp file.

Verified assertions:

- Provider A registered/validated/approved/selected via real `ProviderAdmin`; first chat reply is
  Provider A's reply with `Authorization: Bearer <synthetic A>`; B has zero requests.
- NL status question reports Provider A and its model; NL configure-intent reports the secure
  onboarding steps and `/provider add` without claiming mutation.
- Owner registers Provider B with `/provider add` (vault ref only); `/provider validate` runs exactly
  one synthetic probe; `/provider activate` yields `approval_id`.
- Wrong actor (`999999`) cannot consume the approval at service level (`PermissionError`) or through
  Telegram; approval stays `pending`, B stays `validated`.
- Owner `/provider approve` → B `active`, A `fallback`; `/provider use B` → setting persisted,
  `llm.mode=auto`; next chat reaches B with `Bearer <synthetic B>` and A gets no new completion.
- Simulated restart (new `Deps` on same SQLite + budget ledger): B still selected, `used_requests`
  not reset, next chat reaches B.
- B forced to 503: request reaches B, consumes a budget slot, reply contains no A content, A gets no
  request, selection remains B. Owner `/provider activate A` + `/provider approve` + `/provider use A`
  re-activates and selects A; next chat reaches A.
- Budget ledger events include reservation models for both A (`gpt-4o-mini`) and B
  (`gemini-3.5-flash-lite`); `verify_ledger()` passes.
- Neither synthetic credential appears in replies, stored messages, approvals, audit details, vault
  ciphertext bytes, logs, budget JSON, or provider request bodies; provider request logs confirm
  each host only received its own bearer token outside the body.
- Second test: raw `api_key=` in chat is rejected, the raw value is absent from stored `Message.text`,
  `Message.content`, and `Event.payload`, unknown model pricing fails closed, `/provider help`
  works, no provider row created, and non-owner `/provider list` yields no provider data.
- Additional tests: `test_redact_chat_credentials_masks_assignments_and_provider_commands`,
  `test_failed_activation_closes_consumed_approval_truthfully`.

## 5. Restart persistence, migration and rollback

- Restart verified by closing the harness and reopening the same SQLite file and budget ledger
  (`tests/test_provider_ab_workflow.py`, `tests/test_provider_persistence_restart.py`).
- Migration `0011_capability_registry` creates provider/integration tables + history + usage windows;
  schema/migration tests pass on temporary SQLite. Production Postgres migration was not run.
- Failure recovery is owner-driven only: no automatic fallback, no retry. Re-activation of a
  `fallback` provider requires a fresh hash/version-bound approval. If activation fails after the
  approval was claimed (for example the activation probe returns unhealthy), the approval is closed
  as `rejected` with an audit row (`capability.provider_activation.failed`); the owner must issue a
  new `/provider activate` proposal after re-validation.
- Known fail-closed race: activation and selection are separate transactions; if a concurrent
  approval moves the selected provider to `fallback` after `/provider use`, the next inference is
  refused (`LLMUnavailable`) rather than silently switching; the owner clears/reselects.

## 6. Credential and permission security

- AES-GCM envelope `SVLT\x01`; AAD binds secret ID, owner UUID, purpose; owner-scoped table and vault
  API. Missing/malformed key fails closed before session factory creation in the CLI.
- Telegram command parser rejects raw credential keys (`api_key`, `token`, `password`, `secret`,
  `key`, etc.), rejects duplicate fields and non-allowlisted metadata keys, and only accepts
  `vault://`/`secret://` references; `ProviderAdmin` verifies the referenced secret exists for the
  owner and `ProviderRuntime` resolves only with purpose `llm_provider`. Command error text is
  passed through `redact_chat_credentials` before replying.
- Gateway/inbox persists redacted chat text and payloads (`core/security/error_sanitizer.py`):
  credential-labeled assignments, bearer values and key-shaped tokens are masked before the
  `messages`/`events` rows are written; valid `vault://`/`secret://` references and normal provider
  metadata are preserved. The provider status reply distinguishes "registry not configured" from an
  unexpected lookup failure and does not claim a legacy route on unexpected failure.
- Approval gate is enforced in code (`_require_owner` + conditional `pending` update + hash/version
  check); the model cannot grant permissions. The optional grant service (`capability_grants.py`) is
  tested but not required for this workflow; no new grant was silently issued.
- No real credential values were used; no secret was printed or committed.

## 7. Tests and quality gates

- Focused provider/security/handler/migration/staging batch: **163 passed** (then 16 passed after
  final cleanup).
- Controlled E2E: **2 passed** (`tests/test_provider_ab_workflow.py`).
- Full regression (final, after the independent security review fixes): **2,102 passed,
  6 skipped** (prior slice base was 2,071 passed, 6 skipped). Skips are host platform constraints:
  symlink creation, case-insensitive filesystem collision, POSIX-only runtime.
- Focused provider/security/handler/migration/staging batch: **169 passed**; controlled E2E:
  **2 passed**.
- Mypy: **164 source files clean**.
- Ruff check: clean on apps/core/scripts/tests/migrations. Ruff format: all touched/new
  provider workflow/security files formatted; pre-existing formatting drift in unrelated older files
  was left untouched to keep the slice narrow.
- `uv lock --check` / staging test: `tests/test_phase06_railway_staging.py` passes with the new
  modules staged under existing `apps/`/`scripts/` directories.
- **Not verified live:** no real provider endpoint, no Railway service, no production DB, no
  external network call.

## 8. Release state

- Worktree based on `e90eccd`; changes are being finalized into a single immutable candidate commit
  after this report and final verification. No deployment was performed.
- Production service remains on the previously reported deployment `b2eba148` (`e90eccd`); no
  Railway command was run in this iteration.
- Rollback point: `e90eccd` (previous production baseline) and the pre-sprint working-tree checkpoint
  at `%TEMP%\sahayak-pre-provider-vertical-20261223-153010` (tracked patch + untracked archive).
- Deployment requires separate explicit owner authorization for the exact candidate commit SHA.

## 9. Remaining concrete prerequisites

1. **Hermes worker/bridge dynamic routing:** `core/model_bridge.py` / Hermes worker route still uses
   the static Token Harbor model `sahayak-qwen37-flash`; worker provider keys must remain absent from
   worker env by design. Extending the bridge (or defining an eligible-route contract) is required
   before agent-task inference can honor the selected provider.
2. **Live endpoint validation:** production `Deps.provider_endpoint_validator` is `None`, so DNS-hosted
   endpoints fail closed (`endpoint address validation is required`); only public IP literals pass,
   which is impractical for TLS. A reviewed DNSSEC-validating resolver must be wired before live
   onboarding of normal provider hostnames. Controlled tests inject a fake resolver.
3. **Pricing catalog:** approved pricing is limited to models in `core.api_budget.PRICES` (plus
   `custom`/`llm` provider-type keys). New models need reviewed pricing entries in the existing
   catalog (single source of truth) before registration.
4. **Owner credential onboarding:** still requires the protected operator CLI step; no Telegram-native
   key entry or public credential portal exists (intentionally, per security boundary).
5. **REST/MCP/browser/research:** remain as previously reported — REST live transport disabled
   (pinned-IP TLS missing), remote MCP not wired to durable runtime store, browser unavailable,
   research fetcher SSRF pinning not implemented. Disabled state does not interfere with the verified
   provider workflow.
6. **Production migration:** Alembic 0011 requires a verified production backup/restore rehearsal and
   explicit migration execution before deployment.

## 10. Owner instructions (accurate for this candidate)

- "What AI provider and model are you currently using?" → trusted current selection/legacy route.
- "I want to configure and use a different OpenAI-compatible AI provider." → secure onboarding steps.
- Operator terminal: `python scripts/sahayak_secret.py store --owner <uuid> --label <label>` (hidden key prompt).
- Telegram: `/provider add ...`, `/provider validate <id>`, `/provider activate <id>`,
  `/provider approve <apr_...>`, `/provider use <id>`, `/provider clear`, `/provider list`, `/provider help`.
- Never send API keys in Telegram chat; only `vault://<id>` references are accepted.
- Disabled/unimplemented integrations remain disabled and are not claimed as operational.
