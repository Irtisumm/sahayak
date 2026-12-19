# Phase 06 — optional Beacon (`beacon.host`) website publishing

## Status

**Implemented locally and verified offline (2026-12-15).** A new, disabled-by-default
adapter publishes an explicitly supplied generated static-site directory to
`beacon.host` using the verified public HTTP API. No account was created, no API
key was used, no generated content was sent externally, no live network call was
made in tests, and no commit/push/deploy was performed.

**Deployment status: blocked on owner action.** Enabling and performing the first
live publish requires an owner-provided `chk_...` API key in the deployment secret
environment plus explicit owner approval. The account-authenticated publish flow is
implemented from the public official docs/OpenAPI but has **not** been exercised
against the live service.

## Ownership and files changed

The autonomous task-flow wiring now also edits `apps/agent_tasks.py` and adds
`apps/website_publishing.py` plus `tests/test_phase06_beacon_task_flow.py`.
`core/config.py`, `.env.example`, deployment files, and production were not edited.

| Path | Purpose |
|---|---|
| `core/publishing/__init__.py` | Namespace package; no import side effects. |
| `core/publishing/beacon/__init__.py` | Public adapter exports. |
| `core/publishing/beacon/config.py` | Validated env-driven configuration (disabled by default, credential-safe repr/errors). |
| `core/publishing/beacon/errors.py` | Safe structured error hierarchy + `safe_log_fields`. |
| `core/publishing/beacon/manifest.py` | Deterministic generated-site manifest validation and bounded local reads. |
| `core/publishing/beacon/publisher.py` | Async HTTP adapter (create/update manifest → upload → finalize), URL/response validation, timeouts/caps, `publish_generated_site()` entry point. |
| `apps/website_publishing.py` | New task-artifact site detection, safe staging, slug derivation, and `publish_task_site()` helper. |
| `apps/agent_tasks.py` | Existing runner now calls the optional publisher before enqueueing the summary; appends the live URL on success and remains non-gating. |
| `tests/test_phase06_beacon_task_flow.py` | New fully offline task-flow publish tests (fake runner/outbox + `httpx.MockTransport`). |
| `deploy/cloud/beacon/beacon.env.example` | Configuration placeholders only (no real secrets). |
| `tests/test_phase06_beacon.py` | Fully offline mock/transport tests. |
| `docs/phase06/beacon.md` | This document. |

## Beacon facts verified from public, unauthenticated sources (2026-12-15)

Fetched with `curl`/`WebFetch` without an account or credentials:

- `https://beacon.host/` — returns Markdown product overview. Public docs include:
  - static sites are served at `https://<slug>.beacon.host`; Workers at
    `https://<slug>.worker.beacon.host`.
  - **No custom domains and no team workspaces** ("You need a custom domain or
    team workspaces: beacon.host doesn't have them."; MCP docs table also marks
    custom domains `No`).
- `https://beacon.host/skill.md` (metadata version `3.3.0`) — agent publishing
  guide, full endpoint overview, errors, limits, MCP pointer.
- `https://beacon.host/openapi.json` — OpenAPI `3.1.0`, API info version `1.3.0`,
  `servers[0].url = https://beacon.host`; security schemes:
  - `bearerApiKey`: HTTP Bearer API key from `POST /v1/auth/verify-otp`, documented
    format `chk_...`.
  - `claimToken`: header `X-Claim-Token` (`ctk_...`) for anonymous sites.
- `https://beacon.host/llms-full.txt` — full API reference (sites, versions,
  metadata, workers, errors, MCP).
- `https://beacon.host/llms.txt`, `https://beacon.host/v1` — documentation index.
- `https://beacon.host/v1/limits` — live unauthenticated JSON (HTTP 200).
- `https://beacon.host/v1/capabilities` — live unauthenticated JSON (HTTP 200):
  `metadataVersion=2`, `storage.d1=false` without auth, `logs=true`, `crons=true`,
  `billing=true`.
- `https://beacon.host/v1/sites` unauthenticated probe returned HTTP 401
  `{"error":"unauthorized"}`, confirming Bearer auth is required for list-sites.
- `https://beacon.host/mcp` and `https://beacon.host/mcp.md` — remote MCP server
  documentation: endpoint `https://beacon.host/mcp`, Streamable HTTP, stateless,
  **no OAuth**; optional `Authorization: Bearer chk_...`; tools `publish_site`,
  `get_site`, `get_docs`; slug is 3–63 lowercase letters, digits and hyphens.

### Verified authentication model

- Anonymous: no account; publish via `POST /v1/publish` or three-call
  `POST /v1/sites`; anonymous sites last 24 hours and return `claimToken` /
  `claimUrl`; `X-Claim-Token: ctk_...` is required to finalize/update/delete/claim
  an anonymous site. Claim requires both Bearer key and `POST /v1/sites/<slug>/claim`
  with `{"claimToken": "ctk_..."}`.
- Account: email one-time code (no password):
  `POST /v1/auth/send-otp {"email": ...}` → 6-digit code; `POST /v1/auth/verify-otp
  {"email": ..., "code": ...}` → `{"apiKey": "chk_..."}`. Failed attempts/expiry:
  6-digit code, 10-minute TTL (600 s), 5 wrong attempts cancel, OTP limits from
  `/v1/limits` (`otpSendsPerHourPerIP=5`, `otpVerifiesPerHourPerIP=10`).
- Owned use sends `Authorization: Bearer chk_...`. With a key sites have no expiry
  unless set, `GET /v1/sites`, `GET /v1/account`, and versions/rollback work.

### Verified limits (live `/v1/limits` + public docs)

| | Anonymous | Free account | Beacon Plus ($4/mo; first month $1) |
|---|---|---|---|
| Site lifetime | 24 h (`siteLifetimeSeconds=86400`), claim link keeps it | No expiry (`siteLifetimeSeconds=null`) | No expiry |
| Publishes/hour | 5 per IP (`publishesPerHourPerIP=5`) | 60 per account (`publishesPerHourPerAccount=60`) | 60 |
| Max file | 250 MB (`maxFileBytes=262144000`) | 5 GB (`maxFileBytes=5368709120`) | 5 GB |
| Site size / files | 10 GB, 10,000 files (`maxSiteBytes=10737418240`, `maxFilesPerVersion=10000`) | same | same |
| Total file storage | not counted (24 h sites) | 10 GiB (`plans.free.storage.fileBytes=10737418240`) | 500 GiB (536870912000) |
| One-request `/v1/publish` | up to 4 MB, 1,000 files | up to 10 MB, 1,000 files | 10 MB, 1,000 files |
| MCP `publish_site` | up to 4 MB, 1,000 files | up to 10 MB, 1,000 files | 10 MB, 1,000 files |
| Workers | not available | 25 Workers, 3 MB bundle each, 20,000 requests/day (30 new per 30 days) | 25 Workers, 100,000 requests/day, D1 |
| Password protection | yes | yes | yes |

Other verified technical limits: presigned upload URL TTL 1 hour
(`uploadUrlTTLSeconds=3600`); upload URL refresh 10/hour/site; multipart threshold
250 MB with 8 MiB parts; `sites.maxRequestBodyBytes=2097152`; site versions kept;
`200.html`/`_shell.html` enables SPA fallback; `404.html` custom not-found. Free
plan D1 is false (`plans.free.d1=false`); Plus adds D1 and plain-text vars.

### Verified publish/update workflow used by this adapter

Official docs/OpenAPI confirm these exact endpoints under base URL
`https://beacon.host`:

1. `POST /v1/sites` (optional `Idempotency-Key` for authenticated creates) with JSON
   `{"slug": "...", "files": [{"path", "size", "contentType", "hash"}]}`, where
   `hash` is `sha256:<64 lowercase hex>`; requires `Authorization: Bearer`. Returns
   `site` (`slug`, `url`), `version` (`id`, `finalizeUrl`), `uploads.pending[]`
   (`path`, `uploadUrl`, `uploadMethod`) and `uploads.skipped[]`.
2. `PUT <uploadUrl>` for each pending file with the exact declared `Content-Type`
   (presigned Cloudflare R2 URL, docs: `*.r2.cloudflarestorage.com`; upload URLs
   expire after 1 hour).
3. `POST <finalizeUrl>` (`/v1/sites/<slug>/versions/<versionId>/finalize`) with
   `Authorization: Bearer` (owned) or `X-Claim-Token` (anonymous). Site is live
   immediately after finalize.

Updates: `GET /v1/sites/<slug>` (Bearer; 404 if absent/not owned), then
`POST /v1/sites/<slug>/versions` with `{"files": [...]}` using the same
upload→finalize flow. `POST /v1/sites` with an existing slug returns `409`.
Other documented operations (not implemented in this adapter): `POST /v1/publish`,
`POST /v1/upload`, password/metadata/delete/rollback/refresh/upload-complete
endpoints, `GET /v1/limits`, `GET /v1/capabilities`, `GET /v1/account`, claim,
and the Workers API (`POST /v1/workers`, `/v1/workers/<slug>/deploy`, secrets, D1,
etc.). MCP is available at `https://beacon.host/mcp` but is not used by this
adapter.

### Unknowns / not verified live

- **No account exists and no API key was created.** No OTP was requested or
  verified. Authenticated create/upload/finalize responses were not observed live;
  the adapter follows the documented OpenAPI/HTTP contract and fails closed on
  any unexpected shape.
- **No real publish was performed.** Anonymous or account publish against the
  live service is untested end-to-end; only the HTTP contract is verified from
  public docs and unauthenticated GET probes.
- Real `chk_...` key length/character set beyond the documented prefix was not
  observed. The adapter validates `^chk_[A-Za-z0-9_-]{8,255}$`; if Beacon issues a
  different format, configuration fails with a clear variable-name error (no
  secret echo).
- Exact live error payload shapes for every status are documented (`{"error":...}`,
  optional `code`, `hint`, `retryable`, etc.) but only safe structured fields
  (`status`, sanitized `provider_code`, `retryable`, `ambiguous`) are surfaced.
- MCP `tools/list` / MCP publish was not exercised; its docs claim no OAuth and
  three tools. No MCP client/SDK is added to Sahayak.
- Workers, D1, custom domains (unavailable), anonymous claim flow, password,
  metadata, expiry, rollback and storage quotas are not implemented by this
  adapter. Free-tier/Plus terms and acceptable-use/privacy policies should be
  reviewed by the owner before publishing content.

## Implementation behavior and safety properties

- **Disabled by default.** `SAHAYAK_BEACON_ENABLED=false`; `BeaconConfig`
  `enabled=False`. Importing `core.publishing.beacon` performs no env read, file
  read, or network call. `publish_generated_site()` returns `None` immediately when
  disabled — no site directory read, no HTTP client, no request.
- **Account mode only.** Enabling requires a valid `chk_...` API key
  (`SAHAYAK_BEACON_API_KEY`). Anonymous 24-hour/claim-token publishing is
  deliberately not implemented because autonomous updates need an owned site;
  the adapter refuses enabled operation without a key.
- **Only verified origins/paths.** API origin is fixed to `https://beacon.host`
  (not configurable) and only the verified `/v1/sites` create/update/finalize
  paths are called. `version.finalizeUrl` must be a relative or `https://beacon.host`
  `/v1/sites/<slug>/versions/<id>/finalize` path; `uploads.pending[].uploadUrl`
  must be HTTPS on `beacon.host` or `*.r2.cloudflarestorage.com` (no embedded
  credentials, no non-default port, no fragment). `site.url` must be
  `https://<slug>.beacon.host`.
- **Credentials never leak.** The API key is excluded from config repr/str and
  never placed in error messages. The presigned upload PUT sends **only**
  `Content-Type` — no `Authorization` and no `X-Beacon-Client` headers. Provider
  response bodies and transport exception text are never copied into errors or
  logs. Callers log `safe_log_fields(exc)` only (`error_code`, `retryable`,
  `ambiguous`, optional `status`, sanitized `provider_code`).
- **No redirects/proxy env.** The adapter creates `httpx.AsyncClient` with
  `follow_redirects=False` and `trust_env=False` (no environment proxy
  credential exposure). Injected clients in tests use `httpx.MockTransport`.
- **Bounded timeouts and caps.** Per-request total timeout via
  `asyncio.timeout` plus httpx timeout (`SAHAYAK_BEACON_TIMEOUT_SECONDS`, default
  30 s, 1–120 s). Response bodies are streamed and capped at
  `SAHAYAK_BEACON_MAX_RESPONSE_BYTES` (default 4 MiB, 1024–16 MiB). Local site
  reads are capped at `SAHAYAK_BEACON_MAX_SITE_BYTES` (default 25 MiB, hard
  100 MiB) and `SAHAYAK_BEACON_MAX_FILES` (default 1,000, hard 10,000 per Beacon
  docs). A file is read once with a hard read limit; those exact bytes are
  hashed and then uploaded.
- **Deterministic manifest validation.** Walks the explicit site directory only,
  never follows links (rejects symlinks/junctions), rejects traversal, absolute
  paths, backslashes, empty segments, `.`/`..`, control/non-printable characters,
  `\ : * ? " < > | # %`, trailing dots/spaces, Windows reserve device names
  (`CON`, `NUL`, ...), non-NFC paths, and case-insensitive path collisions.
  Requires root `index.html`; excludes only top-level `.git` and `.beacon`.
  Files are sorted by relative POSIX path; hashes are `sha256:<hex>`; content
  types come from a fixed extension map (no host-dependent `mimetypes`); manifest
  entries are `path`, `size`, `contentType`, `hash`. Manifest digest is SHA-256
  of canonical JSON.
- **No automatic retries.** A failed upload/finalize is reported as an error and
  never silently retried (avoiding duplicate creates). Update mode performs
  `GET /v1/sites/<slug>` (200 → `POST /v1/sites/<slug>/versions`; 404 → create;
  other → error). Create on an existing slug returns `409` unless update mode is
  enabled.
- **Ambiguity is explicit.** Upload/create failures leave the live site
  unchanged. If the finalize request times out, has a network error, or returns
  HTTP 500/502/503/504/409, the outcome is marked `ambiguous=True`
  (`BeaconOutcomeUnknownError`, code `outcome_unknown`): the version may already
  be live, so callers must verify `GET /v1/sites/<slug>` before retrying. Finalize
  HTTP 4xx rejections other than 409 are unambiguous errors.
- **No title/password/expiry/domain management.** Only static file publishing and
  updates are managed. Custom domains are unavailable at Beacon; no custom domain
  is requested or claimed.

## Configuration (placeholders only)

See `deploy/cloud/beacon/beacon.env.example`. No real values belong in the repo
or chat. Configuration is loaded only when explicitly requested via
`BeaconConfig.from_env()`, `BeaconConfig.from_env(mapping)`,
`BeaconConfig.from_settings(settings)` (matching lowercase
`sahayak_beacon_*` attributes), or direct `BeaconConfig(...)`.

| Env var | Default | Validation / notes |
|---|---|---|
| `SAHAYAK_BEACON_ENABLED` | `false` | Explicit opt-in; true/false, 1/0, yes/no, on/off. |
| `SAHAYAK_BEACON_API_KEY` | `""` | Required when enabled; `chk_...` format; never echoed/logged; excluded from repr. |
| `SAHAYAK_BEACON_SLUG` | `""` | Optional; 3–63 lowercase letters/digits/hyphens, alphanumeric ends; required for `update_existing`. |
| `SAHAYAK_BEACON_UPDATE_EXISTING` | `false` | If true, update an owned existing slug via versions endpoint; GET 404 falls back to create. Requires slug. |
| `SAHAYAK_BEACON_TIMEOUT_SECONDS` | `30` | Finite 1–120. |
| `SAHAYAK_BEACON_MAX_SITE_BYTES` | `26214400` (25 MiB) | Integer 1–104857600 (100 MiB hard cap). |
| `SAHAYAK_BEACON_MAX_FILES` | `1000` | Integer 1–10000 (Beacon per-version cap). |
| `SAHAYAK_BEACON_MAX_RESPONSE_BYTES` | `4194304` (4 MiB) | Integer 1024–16777216 (16 MiB hard cap). |

`Settings` in `core/config.py` and the root `.env.example` were **not** edited by
this workstream. For an `.env`-file deployment, either wire matching
`sahayak_beacon_*` fields into `Settings` (then pass to
`BeaconConfig.from_settings`) or ensure the variables are present in the process
environment (`BeaconConfig.from_env()` reads `os.environ` only, never `.env`).

## Autonomous task-flow integration (implemented)

`apps/agent_tasks.py` now attempts optional Beacon publishing for each successful
manifest before building/enqueueing the summary outbox entries:

- **Trigger:** a successful manifest whose artifacts contain a root `index.html`
  under the task result directory (`<results_dir>/<slug>/`, e.g.
  `workspace/index.html` plus assets). Non-website tasks without `index.html`
  are untouched and make no network calls.
- **Disabled / zero side effects:** unless `SAHAYAK_BEACON_ENABLED=true` with a
  valid `chk_...` key, `apps/website_publishing.publish_task_site()` returns
  immediately. Disabled tasks perform no site-file reads, no publish call, and
  no network request; the ack, manifest summary, documents, and R2 hook behave
  exactly as before.
- **Safe staging:** only manifest artifact paths that are regular files inside
  the task directory (no links/junctions, no traversal/escape) are considered.
  Files are verified against the manifest size (and optional `sha256`), copied
  into a disposable `TemporaryDirectory` preserving site-relative paths,
  validated with Beacon's path rules, and removed afterwards. Evidence, session,
  manifest, credential, `.env`, log, key, and secret files are never staged or
  published.
- **Slug:** explicit `SAHAYAK_BEACON_SLUG` is respected; otherwise a
  deterministic valid slug `sahayak-site-<12-hex>` is derived from the task slug.
- **Summary URL:** on success the live `https://<slug>.beacon.host` URL is
  appended to the manifest summary before the summary outbox row is committed
  with the existing `agent-task:<slug>:summary` dedupe key, so durable ordering
  remains ack → summary (with URL) → documents.
- **Failures non-gating:** any publish/configuration/staging error is caught;
  only `safe_log_fields(exc)` (error code, retryable, ambiguous, status, provider
  code, or unknown exception type) is logged at `agent_task.beacon_publish_failed`.
  Artifact delivery continues, the summary is left unchanged (no false publish
  claim), and no retry is attempted. Ambiguous finalize (`outcome_unknown`,
  `ambiguous=true`, `retryable=false`) is reported without retrying.
- **R2 archival:** optional R2 archival remains after outbox enqueue and
  non-gating; staged copies are never archived.

Tests (`tests/test_phase06_beacon_task_flow.py`) cover disabled no-read/no-publish,
successful URL-in-summary plus outbox ordering, evidence/log/credential exclusion,
non-website tasks, safe non-gating failure logs, ambiguous finalize without retry,
traversal/outside artifacts, symlink refusal, slug derivation and explicit-slug
validation, using a fake runner, in-memory outbox, and `httpx.MockTransport`.

The adapter has no network or SDK dependency when disabled, so offline/LITE
execution and existing task delivery remain unchanged.

**Live-key blocker remains:** no `chk_...` key exists in any environment and no
live publish has been performed. Enabling Beacon in deployment still requires the
owner to create the account, store `SAHAYAK_BEACON_API_KEY` as a deployment secret
(optionally `SAHAYAK_BEACON_SLUG` / `SAHAYAK_BEACON_UPDATE_EXISTING`), and
explicitly approve the first live publish.

## Owner action needed

1. **Decide/approve use.** Review `beacon.host` terms, privacy, and content
   policies; confirm no custom domain is acceptable (Beacon does not offer custom
   domains) and that the site will live at `<slug>.beacon.host`.
2. **Create the account (owner only, outside this workstream).** Sign in at
   `https://beacon.host/dashboard` or via the email OTP flow
   (`POST /v1/auth/send-otp` → `POST /v1/auth/verify-otp`). Do not share the OTP or
   API key in chat or commit them.
3. **Store the API key as a deployment secret.** Put the real `chk_...` key only
   in the deployment secret environment as `SAHAYAK_BEACON_API_KEY` (placeholder
   in `deploy/cloud/beacon/beacon.env.example`). Optionally set
   `SAHAYAK_BEACON_SLUG` (3–63 lowercase letters/digits/hyphens) and
   `SAHAYAK_BEACON_UPDATE_EXISTING=true` for deterministic updates.
4. **Explicitly authorize enabling and the first live publish.** Set
   `SAHAYAK_BEACON_ENABLED=true` only after approval; perform a controlled test
   publish with non-sensitive content, verify the returned URL, confirm free-tier
   limits (60 publishes/hour, 10 GiB total), and test update/rollback behavior in
   the Beacon dashboard. A real publish sends the generated site content to a
   third party and creates a public URL; it must not be done without owner
   authorization.
5. **Approve enabling autonomous task publishing.** The non-gating hook is now
   implemented in `apps/agent_tasks.py`/`apps/website_publishing.py`; live
   publishing stays off until steps 1–4 are completed. Optional mirroring of
   Beacon variables into `core/config.py`/`.env.example` remains unapplied.

## Local verification

Command (offline; no live network, credentials, or external writes):

```bash
cd "C:/Users/ASUS OLED/projects/sahayak-phase06"
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_beacon.py -p no:cacheprovider
```

Results (2026-12-16, independent Beacon review):

- Command: `python -m pytest -q tests/test_agent_tasks.py
  tests/test_phase06_beacon.py tests/test_phase06_beacon_task_flow.py
  -p no:cacheprovider`
- `116 passed, 1 skipped` in 16.81s — the skipped case is Beacon's real-symlink
  fixture because this Windows host does not permit symlink creation without
  privilege; the new flow test deterministically simulates link detection and
  refuses the artifact without network.
- `ruff check` on `apps/website_publishing.py`, `apps/agent_tasks.py`,
  `tests/test_phase06_beacon.py`, and `tests/test_phase06_beacon_task_flow.py`:
  clean. `mypy` was not re-run in this review.
- Review-confirmed hardening: task artifacts must now be lexically inside the
  task directory before resolution (an outside path that resolves inside via a
  link is ignored), and sensitive filename filtering covers hidden/derived
  variants such as `.credentials.json`, `.manifest.json`, `logs.txt`,
  `log-1.txt`, and `token-abc.json` while keeping legitimate assets such as
  `styles/tokens.css`.
- Added tests cover invalid Beacon configuration failing closed before any site
  read (delivery preserved), failed manifests never publishing even when Beacon
  is enabled, unexpected publish exceptions logging only safe type fields while
  R2 archival still runs, and `SAHAYAK_BEACON_API_KEY` staying out of the runner
  subprocess environment.
- Existing tests cover disabled-mode no-read/no-network behavior, config
  bounds/slug/key redaction, deterministic manifest/content-types/path
  safety/limits, full mocked create→upload→finalize and update workflows,
  server-skipped files, untrusted upload/finalize URLs, malformed response
  failures, HTTP error sanitization, secret/presigned-URL redaction, response
  size caps, timeouts/network failures, ambiguous finalize outcomes, and the
  autonomous task-flow wiring (URL in summary, exclusions, non-gating failures,
  traversal/symlink/slug safety).
- No live endpoint (other than the unauthenticated documentation/limits GETs
  listed above during research) was called by the implementation or tests.
