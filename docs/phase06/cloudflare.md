# Phase 06 — optional Cloudflare edge services evaluation and public-site gateway

**Status: local/offline only.** No Cloudflare account, resource, bucket, Worker,
route, credential, or API call was created or used. Nothing was deployed,
committed, or pushed by this workstream. The accepted runtime remains local
SQLite + InlineQueue + Telegram polling, and the existing private R2 artifact
archive (`docs/phase06/r2-artifacts.md`, `core/cloud/*`, `deploy/cloud/r2/*`) is
preserved unchanged.

Official Cloudflare documentation was fetched on **2026-12-15**. Free-tier
limits and billing terms change; the owner must re-check the linked pages before
provisioning anything. No number below is asserted without a source URL.

## 1. Verified Cloudflare limits and billing prerequisites (2026-12-15)

| Service | Official sources | Workers Free allocation | Key limits / notes | Billing prerequisites (as documented) |
|---|---|---|---|---|
| **R2** (object storage) | [Pricing](https://developers.cloudflare.com/r2/pricing/) · [Limits](https://developers.cloudflare.com/r2/platform/limits/) · [Get started](https://developers.cloudflare.com/r2/get-started/) | **10 GB-month/month** Standard storage; **1M Class A** requests/month; **10M Class B** requests/month; **egress free** (no charge for egress for any storage class) | Free tier applies only to Standard storage, not Infrequent Access; usage rounded up to the next billing unit; `DeleteObject`, `DeleteBucket`, `AbortMultipartUpload` are free operations. Limits: 5 TiB/object (footnote 4.995 TiB), 1,024-byte object key, 8,192-byte metadata, 100,000 default buckets/account, 1,200 REST API requests/5 min, same-key concurrent writes 1/s, 8,192-byte metadata. | Get-started requires an account with an **R2 subscription** added through the dashboard checkout flow. The fetched pages do not state a specific card/payment-method policy, so the owner must check the current checkout terms. No paid plan is required for the included free usage per the pricing page. |
| **Workers** | [Pricing](https://developers.cloudflare.com/workers/platform/pricing/) · [Limits](https://developers.cloudflare.com/workers/platform/limits/) | **100,000 requests/day**; **10 ms CPU** per invocation; no duration charge; subrequests not billed | Free: 128 MB memory/isolate; 50 subrequests/request; 6 simultaneous outgoing connections; 64 env vars/secrets per Worker (5 KB each); request body 100 MB on Free/Pro zone plans; URL 16 KB; headers 128 KB; static assets 20,000 files/version (25 MiB/file); **5 Cron Triggers/account**; 100 Workers. Paid: **$5/month minimum**, 10M requests/month included, 30M CPU-ms included, 5 min max CPU, 10,000 subrequests, 1,000 cron triggers. | Docs say users have access to the Workers Free plan by default; the fetched pages do **not** state a credit-card requirement for Workers Free. Workers Paid starts at $5/month per account. |
| **D1** (edge SQLite) | [Pricing](https://developers.cloudflare.com/d1/platform/pricing/) · [Limits](https://developers.cloudflare.com/d1/platform/limits/) · [Get started](https://developers.cloudflare.com/d1/get-started/) | **5M rows read/day**; **100,000 rows written/day**; **5 GB total storage**; **10 databases** | Free: 500 MB max database size; 7 days Time Travel; 50 queries per Worker invocation; 30 s query duration; 100 bound parameters; 100 columns; 100 KB SQL statement; 6 concurrent connections per Worker invocation; query result size 50 MB (limit effective 2026-11-04). Exceeding daily limits means queries cannot run until reset (00:00 UTC). Paid: 10 GB max DB, 1M databases, first 100k included. | Get-started lists only a Cloudflare account and Node.js as prerequisites; no card requirement stated in the fetched pages. |
| **Durable Objects** | [Pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/) · [Limits](https://developers.cloudflare.com/durable-objects/platform/limits/) | Available on **Free and Paid**; Free supports **SQLite-backed only** (KV-backed paid only): **100,000 requests/day**; **13,000 GB-s/day**; **5M rows read/day**; **100,000 rows written/day**; **5 GB total** SQLite storage; 100 DO classes/account | Per-object/row limits: 8 MB row/string/BLOB, 8 MB combined key+value, 1,000 req/s soft limit per object, 15 min alarm wall time, 30 s default alarm CPU (up to 5 min). The limits page table says 10 GB/object while its FAQ says 1 GB/object on Free — treat the lower/FAQ value as the conservative bound and verify before use. Exceeding free limits may fail operations (daily reset 00:00 UTC). SQLite storage billing for Paid began targeting 2026-01-07 (verify current page). | No credit-card mention in fetched pages; KV backend requires Workers Paid; a paid plan is not required for SQLite-backed Durable Objects on Free. |
| **Vectorize** | [Pricing](https://developers.cloudflare.com/vectorize/platform/pricing/) · [Limits](https://developers.cloudflare.com/vectorize/platform/limits/) | **30M queried vector dimensions/month**; **5M stored vector dimensions**; **100 indexes**; **1,000 namespaces** | Max 20M vectors/index; **1,536 dimensions/vector** (32-bit precision); 10 KiB metadata/vector; 10 metadata indexes; 64 bytes indexed metadata/vector; topK 50 with values/metadata (100 without). Free allocation does not require a paid plan. Paid: 50M queried dimensions/month included, then $0.01/million; 10M stored dimensions included, then $0.05/100M; 50,000 indexes included. | No paid plan required for the free allocation. Empty indexes still consume an index slot. |
| **Browser Rendering / Browser Run** | [Pricing](https://developers.cloudflare.com/browser-rendering/platform/pricing/) · [Limits](https://developers.cloudflare.com/browser-rendering/platform/limits/) | Available on **Free and Paid**: **10 browser minutes/day**; **3 concurrent browsers** (monthly average of daily peak); 1 new browser instance every 20 s; 60 s inactivity timeout (extendable to 20 min via `keep_alive`); Quick Actions 1 every 10 s; `/crawl` 5/day, 100 pages/crawl | Paid: 10 browser hours/month included then $0.09/hour; 10 concurrent browsers included then $2/extra; 200 concurrent sessions; 3 new browsers/s; Quick Actions 30/s. Browser hours are shared across methods; Kitesurf has separate pricing. | No Workers Paid requirement for the free allocation; docs list paid overage rates. |
| **Queues** | [Pricing](https://developers.cloudflare.com/queues/platform/pricing/) · [Limits](https://developers.cloudflare.com/queues/platform/limits/) | **10,000 operations/day**; **10,000 queues/account**; **24 h retention** (non-configurable); no egress/bandwidth charges | Max message **128 KB**; consumer batch 100 messages; `sendBatch` 100 messages or 256 KB; backlog 25 GB; throughput 5,000 messages/s. One operation per 64 KB written/read/deleted; retries each incur a read operation. Paid: 1M operations/month included + $0.40/million; retention up to 14 days; unlimited queues (default 10,000). | No Workers Paid requirement for the free allowance; paid starts at included monthly operations then overage. |
| **Workflows** | [Pricing](https://developers.cloudflare.com/workflows/reference/pricing/) (note: `platform/pricing/` and `platform/limits/` returned HTTP 404 on 2026-12-15) | Included in **Free and Paid** Workers plans: **100,000 requests/day shared with Workers requests**; **10 ms CPU/invocation**; **1 GB-month storage**; **3,000 steps/day** | Paid: 500,000 steps/month included then $0.80 per additional 100,000; 10M requests/month shared with Workers; 30M CPU-ms; step/storage billing starts **2026-08-10**; step count excludes rollback handlers and retries; idle workflow waiting incurs no CPU. | Follows Workers Standard pricing for requests/CPU; no paid plan required for free allowance; paid step/storage billing begins after the stated date. |
| **Cron Triggers** | [Cron Triggers docs](https://developers.cloudflare.com/workers/configuration/cron-triggers/) · [Workers limits](https://developers.cloudflare.com/workers/platform/limits/) · [Workers pricing](https://developers.cloudflare.com/workers/platform/pricing/) | **5 Cron Triggers/account** on Free (1,000 on Paid); **10 ms CPU per trigger** on Free; executions use UTC and count toward Worker requests (pricing page example: hourly cron = 720 requests/month) | Five-field Quartz-like expressions; weekdays 1=Sunday..7=Saturday; no minimum interval stated in docs (every-minute example shown); config propagation can take up to **15 minutes** and scheduled invocations can be missed until propagation completes. | Available with Workers Free; docs do not state a card requirement. Higher CPU/trigger counts are Workers Paid ($5/month minimum). |

**Cost boundary.** Per `AGENTS.md`, paid plans need a configurable cost limit and
explicit owner approval. Nothing in this repository enables a paid plan. Free
limits are shared account-wide and can fail closed when exhausted; the owner
should treat any paid upgrade as a separate decision. R2 additionally requires
adding the R2 subscription in the dashboard checkout; confirm current billing
terms there before enabling.

## 2. What fits Sahayak — and what does not

### Implemented slice: optional public static-site/artifact gateway (R2 + Workers)

Chosen because it is the only requested optional capability that:

- reuses the **already implemented private R2 bucket** and its validated config,
  lazy boto3 transport, integrity checks, retries, and bounded sizes — without
  rewriting or changing `core/cloud/*`;
- adds real value (owner-approved public static site/artifact publishing) while
  keeping the R2 bucket **private** (the Worker uses an R2 binding; no public
  bucket, CORS, or R2 API token in the Worker);
- works with the existing runtime without touching local SQLite persistence,
  the claim-based outbox, InlineQueue, polling, or the Telegram delivery path;
- can be fully tested offline (in-memory object transport + Node executing the
  real Worker source against a mocked R2 binding);
- is **disabled by default**: importing the package never reads env or imports
  `boto3`; disabled publishing returns `None` before touching the filesystem,
  credentials, or network; the deploy templates create no public listener
  (`workers_dev = false`, route commented out).

**How it works**

```
local static dir ──(preflight scan: ASCII allowlisted paths, no symlinks/hidden files,
                    size/count limits, SHA-256)──► R2ArtifactStore.put_object at
   <publish_prefix>/sites/<site>/files/<sha256[:24]>/<relative-path>   (immutable, idempotent)
        │
        └─ after all files succeed ──► mutable manifest
             <publish_prefix>/sites/<site>/manifest.json
             (deterministic JSON; verified HEAD/PUT/HEAD write with retries/ambiguity semantics)

public GET/HEAD ──► Cloudflare Worker (R2 binding SITE_BUCKET, no credentials)
   reads manifest, validates schema/path/key prefix/content-type/size/uniqueness,
   serves ONLY manifest-listed keys under <site>/files/ with bounded response size.
```

- **Immutable files, mutable manifest.** The accepted R2 store rejects
  overwriting a key with different content. File keys are therefore
  content-addressed (`sha256[:24]` prefix), so unchanged files are already
  present on republish and changed files upload under a new key. The site
  manifest is intentionally mutable and is written by a small verified writer
  in `core/cloudflare/publish.py` over the existing `ObjectTransport` protocol
  (same bounded retry/HEAD-verify/ambiguous-outcome behavior; never reports
  ambiguous success). Old content-addressed objects remain in the bucket
  unreferenced after an update; rollback republishing an older directory needs
  no new file uploads and only rewrites the manifest. Owners can add an R2
  lifecycle/cleanup rule later.
- **Preflight before upload.** Hidden entries, symlinks/junctions, unsupported
  extensions, invalid/traversal paths, case-insensitive path collisions,
  destination-key validity/length, file/total/count limits, and manifest-size
  limits fail before any upload. Files are re-read and re-verified against the
  preflight SHA-256 immediately before upload.
- **Safe manifest last.** If any file fails, the manifest is not updated, so a
  partial upload is never advertised or served.
- **Public prefix isolation.** `SAHAYAK_CF_PUBLISH_PREFIX` (default
  `sahayak/public`) must be disjoint from `SAHAYAK_R2_PREFIX` (default
  `sahayak/artifacts`). The Worker derives the allowed file prefix
  (`.../sites/<site>/files/`) from its configured `SITE_MANIFEST_KEY` and
  rejects manifest entries outside it; raw manifest objects are never served.
- **Worker bounds.** GET/HEAD only (request bodies never read); path length
  ≤ 1024; manifest ≤ 512 KiB default / 2 MiB hard; response ≤ 10 MiB default /
  50 MiB hard; ≤ 256 manifest entries; exact path match (no listing, no
  directory index, no redirects, no outbound network); static error strings
  only; `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and
  `Cache-Control: public, max-age=60`.
- **Free-tier fit.** Workers Free provides 100,000 requests/day and 10 ms CPU;
  the Worker does small JSON manifest parsing and streams R2 objects, so keep
  manifests small (the publisher caps 128 files by default, 256 hard). R2 free
  tier provides 10 GB-month Standard storage, 1M Class A and 10M Class B
  operations/month, free egress. If the owner needs very large manifests,
  higher traffic, or >50 MiB responses, Workers Paid is a separate cost
  decision. This feature is **not** required for normal local operation.

**Public-by-design warning.** Anything published here is visible to anyone who
can reach the Worker route. Do not publish personal memory, private task
artifacts, credentials, or `.env` files. The publisher rejects hidden files and
unsupported extensions, but the owner is responsible for the directory
contents.

### Not implemented / not adopted (with reasons)

- **Telegram webhook gateway (Worker/API) — NOT built.** Telegram's Bot API
  states that webhooks and `getUpdates` are "two mutually exclusive ways of
  receiving updates for your bot"; `getUpdates` does not work while a webhook is
  set (`https://core.telegram.org/bots/api#setwebhook`). A webhook Worker
  therefore **cannot coexist with the accepted polling runtime** for the same
  bot token; switching requires an explicit mode change and an owner-approved
  public HTTPS endpoint. Telegram does provide the shared-secret header
  `X-Telegram-Bot-Api-Secret-Token` (1–256 chars of `A-Z a-z 0-9 _ -`), and the
  existing direct webhook path already verifies it in
  `core/channels/telegram.py`/`apps/api/routes/webhooks.py`. Because the
  acceptance constraint requires coexistence with polling and no mandatory
  public listener, no Cloudflare Telegram gateway source was added. Polling
  remains the default and only active intake.
- **D1 — not adopted.** The accepted runtime's durable store is local SQLite
  (`sqlite+aiosqlite:///./data/sahayak.db`) plus claim-based outbox and
  InlineQueue. D1 would introduce a second persistence path/dual-write
  consistency burden, network dependency, and edge quotas; R2 already provides
  optional off-host artifact backup/recovery. Revisit only if an edge-latency or
  multi-host requirement is explicitly approved.
- **Durable Objects — not adopted.** A second durable edge state store is
  redundant with the accepted SQLite scheduler/outbox/inbox; hosting it also
  requires a Worker runtime and code path. Free tier is SQLite-backed only and
  has daily request/storage limits.
- **Vectorize — not adopted.** Semantic embeddings are optional and local
  (`MEMORY_SEMANTIC_ENABLED=false` by default; local Ollama `bge-m3` 1024-dim;
  degraded keyword+structured fallback is the zero-cloud baseline). Vectorize
  would export memory-derived vectors off-host and add an index sync path; no
  value until embeddings are enabled and an owner privacy decision is made.
- **Browser Rendering / Browser Run — not adopted.** Free allocation is 10
  browser minutes/day (3 concurrent browsers) — too small for reliable general
  browser tasks, and the accepted Hermes worker isolation explicitly forbids
  browser tools while `run_code` stays disabled.
- **Queues — not adopted.** Cloudflare Queues would duplicate/replace the
  accepted durable SQLite inbox/claim-based outbox/InlineQueue topology and add
  an external broker dependency; no need.
- **Workflows — not adopted.** The local durable scheduler and task runtime
  already cover scheduled/agent work; Workflows adds Worker-hosted orchestration
  and cloud dependency for no required capability.
- **Cron Triggers — not adopted.** The accepted scheduler persists schedule
  state in SQLite and polls locally; Cloudflare Cron would duplicate it, count
  against Worker requests, can miss invocations during propagation, and would
  require an exposed callback path.

## 3. Configuration (new, self-contained; coordinator wiring pending)

This workstream added **new files only** and did not edit `core/config.py`,
`.env.example`, `pyproject.toml`, or `uv.lock`. To wire the publisher into
`Settings` later, add matching lowercase `sahayak_cf_publish_*` fields and
mirror the names below in `.env.example`; `CloudflarePublishConfig.from_settings`
already accepts such an object. Bucket/endpoint/credentials use the existing
`SAHAYAK_R2_*` variables/settings.

| Env variable (`core/cloudflare/config.py`) | Default | Validation / notes |
|---|---|---|
| `SAHAYAK_CF_PUBLISH_ENABLED` | `false` | Explicit opt-in; true/false, 1/0, yes/no, on/off. Disabled = no site scan, no credential read, no SDK import, no network. |
| `SAHAYAK_CF_PUBLISH_SITE` | `""` | Required when enabled. 1–48 lowercase letters/digits/hyphens, starting with a letter/digit. Appears in keys and manifest. |
| `SAHAYAK_CF_PUBLISH_PREFIX` | `sahayak/public` | Safe slash-separated object-key segments; must not equal, contain, or be inside `SAHAYAK_R2_PREFIX`. |
| `SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES` | `10485760` (10 MiB) | 1..52428800 (50 MiB); must not exceed `SAHAYAK_R2_MAX_ARTIFACT_BYTES`. |
| `SAHAYAK_CF_PUBLISH_MAX_TOTAL_BYTES` | `52428800` (50 MiB) | 1..268435456 (256 MiB). |
| `SAHAYAK_CF_PUBLISH_MAX_FILES` | `128` | 1..256 (matches Worker manifest entry cap). |

Existing R2 values still apply: `SAHAYAK_R2_ENABLED`, `_ENDPOINT`, `_BUCKET`,
`_PREFIX` (default `sahayak/artifacts`), `_REGION`, `_ACCESS_KEY_ID`,
`_SECRET_ACCESS_KEY`, `_MAX_ARTIFACT_BYTES`, `_TIMEOUT_SECONDS`, `_MAX_RETRIES`,
`_RETRY_BACKOFF_SECONDS` (see `docs/phase06/r2-artifacts.md` and
`deploy/cloud/r2/r2.env.example`). Credentials are read only from the deployment
secret environment; the CLI accepts no credential arguments and never prints
credentials.

Worker environment (`wrangler.toml`): `SITE_BUCKET` (R2 binding; private
bucket), `SITE_MANIFEST_KEY` (must equal
`<publish_prefix>/sites/<site>/manifest.json`), `MAX_RESPONSE_BYTES` (default
10485760, hard 52428800), `MAX_MANIFEST_BYTES` (default 524288, hard 2097152).
There are no credentials or secrets in the Worker.

## 4. Files added

| Path | Purpose |
|---|---|
| `core/cloudflare/__init__.py` | Side-effect-free package marker. |
| `core/cloudflare/config.py` | Validated, disabled-by-default publishing config + env/settings loaders. |
| `core/cloudflare/errors.py` | Safe `CloudArtifactError` subclasses. |
| `core/cloudflare/publish.py` | Preflight scan, allowlist, content-addressed keys, verified upload, mutable manifest writer, `publish_public_site`. |
| `core/cloudflare/publish_site.py` | Operator CLI (`python -m core.cloudflare.publish_site <site_dir>`). |
| `deploy/cloud/cloudflare/publish.env.example` | Placeholder env names only (`ENABLED=false`); no credentials. |
| `deploy/cloud/cloudflare/public-site-gateway/worker.mjs` | Read-only manifest-allowlisted Worker using R2 binding. |
| `deploy/cloud/cloudflare/public-site-gateway/wrangler.toml.example` | Placeholder Wrangler config; `workers_dev = false`; route commented out. |
| `deploy/cloud/cloudflare/README.md` | Owner deployment/verification notes. |
| `tests/test_phase06_cloudflare_services.py` | Offline config, publisher, CLI, static, and mocked-Worker tests. |
| `docs/phase06/cloudflare.md` | This document. |

## 5. Owner setup runbook (external/account steps — NOT performed here)

Do these only with owner authority. Check current Cloudflare pricing/billing
terms first; nothing is created by the repository or tests.

1. **R2 bucket + scoped token (owner action).** Follow
   `docs/phase06/r2-artifacts.md` steps 1–2: enable the R2 subscription via
   dashboard checkout, create a dedicated **private** bucket, create a
   bucket-scoped R2 API token with Object Read & Write only, and place
   `SAHAYAK_R2_*` values in the deployment secret environment. Keep public
   bucket access/CORS/custom domain disabled.
2. **Publisher environment (owner action).** Copy the names from
   `deploy/cloud/cloudflare/publish.env.example`; set
   `SAHAYAK_CF_PUBLISH_SITE` to a site slug, keep the default disjoint prefix
   (or choose another disjoint prefix), and keep
   `SAHAYAK_CF_PUBLISH_ENABLED=false` until ready.
3. **Worker deploy (owner-approved, not run here).** Copy
   `deploy/cloud/cloudflare/public-site-gateway/wrangler.toml.example` to
   `wrangler.toml`; set `bucket_name` to the private bucket and
   `SITE_MANIFEST_KEY` to
   `<publish_prefix>/sites/<site>/manifest.json`. The example keeps
   `workers_dev = false` and no active route, so nothing is publicly reachable
   until the owner adds an owner-controlled custom domain/route and runs
   `npx wrangler deploy` from that directory. Deploying is an explicit owner
   infrastructure decision; the repository does not run it.
4. **Publish (owner action after enabling).** Set
   `SAHAYAK_CF_PUBLISH_ENABLED=true` in the deployment secret environment and
   run from the repository root:

   ```bash
   python -m core.cloudflare.publish_site <local-static-directory>
   ```

   Exit codes: `0` published, `1` explicit failure (safe code; ambiguous flag
   means retry is idempotent), `2` publishing disabled (nothing uploaded).
   Re-publishing the same directory performs no new PUTs. Do not publish
   private/personal data or secrets.
5. **Verify.** Request `/` (served from `/index.html` if present) and a nested
   asset through the owner route; confirm unlisted paths return `404`, a
   non-GET/HEAD request returns `405`, response headers include
   `X-Content-Type-Options: nosniff`, and the raw manifest path is not served.
   Confirm the bucket is still private and the Worker config points at the
   intended bucket/manifest.
6. **Update / rollback.** Publish a new directory to update the manifest; old
   content-addressed objects remain unreferenced (cleanup is an owner bucket
   decision). Roll back by republishing the previous directory (no new file
   PUTs for unchanged content; manifest reverts). To take the site offline,
   remove/disable the Worker route and/or delete the manifest object (all paths
   become 404); deleting only the Worker leaves the bucket private.

## 6. Local verification

All tests are offline; no provider credentials, account resources, or real
network calls are used.

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_cloudflare_services.py -p no:cacheprovider
```

Coverage: disabled default / no I/O / lazy SDK import with a socket-blocking
audit hook; config validation and no-secret-in-errors; safe path/content-type
allowlist; hidden/symlink/unsupported/case-collision rejection; file/total/count
limits; content-addressed uploads, deterministic manifest-last upload,
idempotent republish, update/rollback behavior, partial-failure fail-closed,
prefix-overlap/disabled-R2/size config errors, local-change integrity, manifest
size cap, CLI exit codes/secret-free output; transient raw timeout/connection
recovery on manifest HEAD/PUT, exponential backoff with the 30-second cap,
interrupted-connection-after-landed-upload recovery via HEAD verification,
exhausted transient failures reported safely as unavailable, unexpected raw
errors kept non-retryable and safely logged without secret/raw provider text,
and an operator-CLI-only boundary check (no `core.cloudflare` wiring in
`apps/`, `deploy/railway/`, or `core/config.py`); Worker static checks; and
Node executing the actual `worker.mjs` against a mocked `SITE_BUCKET` binding
across serving, HEAD, query, traversal/unlisted paths, method rejection,
missing/oversized/malformed manifests, key-prefix/content-type/path/duplicate/
size validation, response caps, configuration errors, storage failures
(static safe `502` body, no raw exception leak), and body cancellation.

Observed result in this worktree: **55 passed, 1 skipped** — the skipped case is
the case-insensitive filename-collision test on a case-insensitive Windows
filesystem; the same collision logic is exercised by `validate_public_path`
unit tests and the scan code. The Node Worker test ran (offline mocked R2
binding), not skipped. No real Cloudflare API, bucket, Worker, or deploy was
called or performed.

Limitations: the Worker is stateless/read-only and does not retry transient R2
binding errors itself; it returns static `502 storage unavailable` / `502 object
unavailable` responses for clients/CDN retries. Publisher write recovery relies
on the shared R2 timeout/retry settings (`SAHAYAK_R2_TIMEOUT_SECONDS`,
`SAHAYAK_R2_MAX_RETRIES`, `SAHAYAK_R2_RETRY_BACKOFF_SECONDS`) and bounded
HEAD-verify semantics; no live Cloudflare timeout/retry behavior was exercised.
