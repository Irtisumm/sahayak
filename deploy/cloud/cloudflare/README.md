# Optional Cloudflare public-site gateway — owner deployment notes

This directory contains placeholder templates only. Implementation and offline
tests are complete in the repository; **no Cloudflare resource, Worker, route,
or credential was created**, and nothing was deployed. The accepted runtime
(SQLite + InlineQueue + Telegram polling) and the existing private R2 artifact
archive are unchanged.

Full evaluation, verified free-tier limits with source URLs, configuration, and
incompatibility notes: `docs/phase06/cloudflare.md`.

## What this adds

- `core/cloudflare/` publisher: uploads a local static directory to the
  **existing private R2 bucket** under a disjoint public prefix, using the
  accepted R2 store for content-addressed, integrity-verified files and a
  verified mutable manifest written last.
- `public-site-gateway/worker.mjs`: optional read-only Cloudflare Worker that
  serves only manifest-listed objects from that private bucket via an R2
  binding (no bucket credentials, no listing, GET/HEAD only, bounded paths /
  manifest / response sizes, no outbound network).
- Disabled by default. While disabled, no site scan, credential read, SDK
  import, or network call occurs.
- Integration boundary: the publisher is a standalone operator CLI only; it is
  not imported by `apps/` or the Railway entrypoint, and `core/config.py` has no
  Cloudflare publish settings. Write retries/backoff/timeouts reuse the shared
  R2 settings (`SAHAYAK_R2_TIMEOUT_SECONDS`, `SAHAYAK_R2_MAX_RETRIES`,
  `SAHAYAK_R2_RETRY_BACKOFF_SECONDS`). Transient manifest timeouts/connections
  are retried with HEAD verification (bounded exponential backoff, 30s cap);
  failure logs and CLI output stay credential-free and omit raw provider text.
  The Worker is read-only/stateless and returns static safe `502` responses on
  R2 binding failures without retrying internally.

## Owner/account steps (not done; check current Cloudflare terms first)

1. **R2 bucket and scoped API token.** Follow `../r2/README.md`: enable the R2
   subscription via dashboard checkout, create a dedicated private bucket and a
   bucket-scoped Object Read & Write token, and put the `SAHAYAK_R2_*` values in
   the deployment secret environment (never in the repo).
2. **Publisher environment.** Copy variable names from
   `publish.env.example`; choose `SAHAYAK_CF_PUBLISH_SITE` and keep the default
   `SAHAYAK_CF_PUBLISH_PREFIX=sahayak/public` disjoint from `SAHAYAK_R2_PREFIX`
   (`sahayak/artifacts`). Leave `SAHAYAK_CF_PUBLISH_ENABLED=false` until ready.
3. **Worker configuration.** Copy
   `public-site-gateway/wrangler.toml.example` to `wrangler.toml`, set
   `bucket_name` to the private bucket, and set `SITE_MANIFEST_KEY` to
   `<publish_prefix>/sites/<site>/manifest.json`. The template keeps
   `workers_dev = false` with no active route, so **no public listener exists
   until the owner adds a custom domain/route**. Deploying the Worker is an
   explicit owner infrastructure action (`npx wrangler deploy` from the gateway
   directory) and was not performed here.
4. **Publish after owner enables.** Set
   `SAHAYAK_CF_PUBLISH_ENABLED=true` in the secret environment, then from the
   repository root:

   ```bash
   python -m core.cloudflare.publish_site <local-static-directory>
   ```

   Exit codes: `0` published, `1` explicit failure (retry is idempotent if
   `ambiguous=true`), `2` disabled (nothing uploaded). Publish only content meant
   to be public; never personal memory, private task artifacts, or secrets.
5. **Verify.** Check `/` and a nested asset respond through the owner route;
   unlisted paths return `404`; POST/PUT return `405`; response headers include
   `X-Content-Type-Options: nosniff`; the manifest object is not directly
   served. Confirm the bucket remains private.
6. **Update / rollback.** Republish a directory to replace the manifest (old
   content-addressed objects stay unreferenced; cleanup is an owner decision).
   Republish the previous directory to roll back. Remove/disable the route or
   delete the manifest object to take the site offline.

## Security and free-tier notes

- Public content is public by design. The publisher rejects hidden entries,
  symlinks, unsupported extensions, traversal/invalid paths, and oversize
  file/total/count sets before upload; the Worker serves only exact paths listed
  in the manifest under `<site>/files/`.
- Workers Free: 100,000 requests/day, 10 ms CPU/invocation, 128 MB memory,
  50 subrequests/request; Cron Triggers are not used. R2 Free (Standard):
  10 GB-month, 1M Class A, 10M Class B/month, free egress. Worker limits:
  manifest 512 KiB default (2 MiB hard), response 10 MiB default (50 MiB hard),
  path 1,024 chars, 256 manifest entries. Verify current limits and billing
  terms at the official URLs in `docs/phase06/cloudflare.md` before enabling.
- No paid plan is enabled by this repository; any Workers Paid upgrade or paid
  Cloudflare resource needs explicit owner approval and a cost limit.

## Tests

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_cloudflare_services.py -p no:cacheprovider
```

Offline only: in-memory object transport for publisher tests and Node (if
available) executing the actual Worker with a mocked R2 binding; one
case-collision test skips on case-insensitive filesystems. No real Cloudflare
API or resource is used.
