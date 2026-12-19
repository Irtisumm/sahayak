# Phase 06 — optional R2 artifact persistence (local implementation)

## Status

**Completed locally, offline:** configuration validation, S3-compatible
storage adapter, safe object-key/path handling, manifest/artifact archival,
integrity-checked recovery, and deterministic tests. No Cloudflare account,
bucket, API token, paid resource, production change, or real network/R2 call
was made or is required for the local work.

**Owner/account work (not done):** creating a private bucket and a bucket-scoped
R2 API token, entering credentials in the deployment secret environment, and
enabling the feature. Those steps are listed separately in the setup runbook
below and may depend on the provider's current account/plan/billing terms.
Nothing in this document asks for credentials in chat or the repository.

The accepted local artifact path and claim-based Telegram outbox remain the
default and only active delivery path. This feature is an optional archive,
not a replacement queue/store.

## Behavior and guarantees

- **Disabled by default.** `SAHAYAK_R2_ENABLED=false` is the default. No
  `boto3`/`botocore` import happens at package import or while disabled; no
  network call or environment read happens at import time. Environment values
  are read only when configuration is explicitly loaded.
- **Provider-agnostic S3 transport.** `core/cloud/store.py` depends on the small
  `ObjectTransport` protocol (`head`, `put`, `get`). The only SDK-specific code
  is the lazy adapter in `core/cloud/s3_transport.py`; tests inject an in-memory
  transport. Signing and crypto are left to the SDK, never hand-rolled.
- **Deterministic remote layout** under the configured prefix:

  ```
  <prefix>/tasks/<task-slug>/manifest.json
  <prefix>/tasks/<task-slug>/artifacts/<sha256(task-relative-path)[:24]>-<safe-name>
  ```

  The remote manifest uses schema `sahayak.r2-artifact-manifest.v1` and contains
  `task_slug`, `ok`, `summary`, `spend`, and entries with task-relative `path`,
  `object_key`, `size`, `sha256`, and `content_type`. It never contains host
  absolute paths.
- **Safe keys and local paths.** Object keys are validated before transport:
  no leading/trailing/empty segments, backslashes, control characters,
  traversal, `.`/`..` segments, query/fragment/percent ambiguity, or overlong
  keys. Local artifact paths must resolve inside the task directory; restore
  rejects traversal, Windows-reserved names, case-insensitive duplicates, and
  file/directory prefix conflicts. Raw local paths/Unicode names are not embedded
  in keys (a path digest plus conservative ASCII filename is used).
- **Bounded size.** Default per-artifact limit is 25 MiB
  (`SAHAYAK_R2_MAX_ARTIFACT_BYTES=26214400`), configurable from 1 byte up to a
  hard 100 MiB cap (`104857600`). Manifests are capped at 1 MiB and 256 artifacts
  per task. Local reads and downloaded object reads are bounded.
- **Integrity and content type.** Persist preflights every local artifact against
  the existing manifest's size and SHA-256 before any upload, then uploads each
  artifact with its SHA-256 digest as metadata and a normalized content type.
  Uploads are verified with a post-PUT HEAD (size + SHA-256 metadata); an
  ambiguous failure is never reported as success. Download/restore verifies
  object size, content type, and the SHA-256 of the downloaded bytes before
  returning or writing anything. SHA-256 metadata may be absent on a generic
  download if the caller supplies an expected digest; manifest fetches require
  integrity metadata.
- **Idempotent upload/download.** Artifacts upload before the manifest; an
  existing deterministic key is accepted only when size and SHA-256 metadata
  match. Different content/missing metadata raises an explicit conflict and is
  never silently overwritten. A retry after a write whose response was lost
  finds the matching object and treats it as already present. Repeating a
  complete persist with unchanged content performs no new PUTs. Restoring never
  overwrites an existing task directory; it stages files privately, verifies all
  checksums, writes a fresh local manifest with absolute paths for the new VPS,
  and publishes the task directory only after everything succeeds.
- **Local artifacts and Telegram are untouched.** Persist only reads local
  files/manifest; it does not modify `manifest.json`, delete/rename artifacts,
  create outbox rows, or call Telegram. Restore creates a new task directory and
  does not enqueue a Telegram message. The existing `agent_tasks` delivery path
  remains the sole owner of the claim-based outbox.

### Retry and failure semantics (at-least-once delivery compatible)

`SAHAYAK_R2_MAX_RETRIES` means retries after the first attempt (default 3 →
4 total attempts). Exponential backoff starts at
`SAHAYAK_R2_RETRY_BACKOFF_SECONDS` (default 0.5 s), doubling per attempt, capped
at 30 s. Only retryable transport failures are retried; integrity conflicts and
validation errors fail immediately.

| Transport outcome | Store behavior |
|---|---|
| Explicit retryable error before a write lands | Retry with backoff; bounded attempts; final error if exhausted. |
| Write may have landed (timeout/connection reset/5xx after PUT) | Outcome is marked **ambiguous**. Retry is safe because the key is deterministic: the next attempt checks HEAD and accepts matching size/SHA metadata. Never reports success on the failed attempt itself. |
| Ambiguous PUT exhausted all attempts | Raises `UploadOutcomeUnknownError` (`code=upload_outcome_unknown`, `ambiguous=true`); message says the outcome is unknown and retrying is idempotent. Callers must not acknowledge an upload as complete. |
| Nonretryable rejection (auth/access denied, conflict, checksum) | Fails immediately with a safe error; no success acknowledgement. |
| Partial task upload (artifact N fails) | Remote manifest is uploaded last, so the task is not advertised as recoverable; retrying the whole call is idempotent for artifacts already stored. |
| Repeated Telegram/queue delivery | Independent of this store; a failed archive must not change or delay the accepted local/Telegram path beyond best-effort integration. Retries may re-run the same operation, so duplicate delivery semantics remain at-least-once. |

### Error sanitization and secrets

- Provider/transport exception text is discarded. The boto3 adapter maps
  failures to a small enumerated safe code (`access_denied`, `throttled`,
  `timeout`, `network_error`, `server_error`, etc.) and never logs or chains raw
  provider messages, signed URLs, or headers.
- All errors derive from `CloudArtifactError` with safe `code`, `retryable`,
  `ambiguous`, `attempts`, and optional `transport_code`. Use
  `safe_log_fields(exc)` (or `error_log_fields` from `apps.cloud_artifacts`) for
  structured logs; it returns only structured fields, never `str(exc)`.
- Configuration errors name environment variables and generic rules only; they
  never echo values. `R2ArtifactConfig` excludes credential fields from `repr`.
  Configured runtime failures log only operation, validated key, attempt,
  transport code, and ambiguity flags.
- Credentials are read from the deployment secret environment only. The CLI
  accepts no credential arguments and reads no `.env` file.

## Configuration reference (shared wiring by coordinator)

The specialist did not edit `core/config.py`, `.env.example`, `pyproject.toml`,
or `uv.lock`. Proposed env names (placeholders are in
`deploy/cloud/r2/r2.env.example`), with matching lowercase `Settings`
attributes:

| Env / Settings field | Default | Validation / notes |
|---|---|---|
| `SAHAYAK_R2_ENABLED` / `sahayak_r2_enabled` | `false` | Explicit opt-in; true/false, 1/0, yes/no, on/off. |
| `SAHAYAK_R2_ENDPOINT` / `sahayak_r2_endpoint` | `""` | Required when enabled. Root `https://` URL, no embedded credentials/path/query/fragment. |
| `SAHAYAK_R2_BUCKET` / `sahayak_r2_bucket` | `""` | Required when enabled. 3–63 lowercase letters/digits/hyphens, alphanumeric ends. |
| `SAHAYAK_R2_PREFIX` / `sahayak_r2_prefix` | `sahayak/artifacts` | Non-empty slash-separated safe segments; no traversal/empty segments. |
| `SAHAYAK_R2_REGION` / `sahayak_r2_region` | `auto` | Letters/digits/hyphens; `auto` is the R2 default. |
| `SAHAYAK_R2_ACCESS_KEY_ID` / `sahayak_r2_access_key_id` | `""` | Required when enabled; access-key format, never echoed. |
| `SAHAYAK_R2_SECRET_ACCESS_KEY` / `sahayak_r2_secret_access_key` | `""` | Required when enabled; bounded/no control chars, never echoed or logged. |
| `SAHAYAK_R2_MAX_ARTIFACT_BYTES` / `sahayak_r2_max_artifact_bytes` | `26214400` | Integer 1..104857600. |
| `SAHAYAK_R2_TIMEOUT_SECONDS` / `sahayak_r2_timeout_seconds` | `30` | Finite number 1..300. |
| `SAHAYAK_R2_MAX_RETRIES` / `sahayak_r2_max_retries` | `3` | Integer 0..5; attempts = retries + 1. |
| `SAHAYAK_R2_RETRY_BACKOFF_SECONDS` / `sahayak_r2_retry_backoff_seconds` | `0.5` | Finite number 0..30. |

`R2ArtifactConfig.from_env()` reads process env or an explicit mapping;
`R2ArtifactConfig.from_settings(settings)` reads matching lowercase attributes.
While disabled, endpoint/bucket/credentials may be absent; any explicitly
supplied endpoint/prefix/bucket values are still validated.

## Integration API (coordinator wiring)

Public helpers in `apps/cloud_artifacts.py`:

- `persist_task_artifacts(task_dir, *, config=None, transport=None, store=None, sleep=None) -> PersistResult | None`
  — returns `None` only when disabled (no SDK import/network). When enabled,
  returns verification metadata or raises `CloudArtifactError`.
- `restore_task_artifacts(task_slug, results_dir, ...) -> RestoreResult`
  — validates remote manifest/artifacts and publishes `<results_dir>/<slug>`;
  fails explicitly when disabled or when the target exists.
- `verify_task_artifacts(task_slug, ...) -> VerifyResult`
  — read-only remote manifest/artifact integrity verification.
- `config_from_env()`, `config_from_settings(settings)`, `r2_enabled()`,
  `error_log_fields(exc)`.
- CLI: `python -m apps.cloud_artifacts {persist,restore,verify} ...`.

Recommended coordinator hook in `apps/agent_tasks.py` (after review): keep the
existing acknowledge/summary/document outbox behavior exactly as is; after the
accepted manifest is read and the accepted Telegram payloads are durably
enqueued, call `persist_task_artifacts` with
`config=config_from_settings(deps.settings)`. Catch `CloudArtifactError` and log
a warning with `safe_log_fields(exc)` only. Do not mark the task failed, change
its summary/captions/documents, retry the outbox, or gate any accepted delivery
on R2 success. The helper derives the task slug from the task directory name
(`<results-dir>/<slug>`), matching the accepted contract.

For `.env`-based deployments, pass config from `Settings` (via
`config_from_settings`) because `persist_task_artifacts()` without `config`
reads process environment only (`os.environ`). The coordinator must add the
mirroring fields to `core/config.py` and `.env.example` after review.

## Dependency / lock recommendation (for coordinator review)

`boto3==1.44.23` and `botocore==1.44.23` are already pinned in `uv.lock` as a
transitive dependency of `litellm`, but `boto3` is not a direct project
dependency. To make the optional adapter self-contained without relying on that
transitive dependency, the minimal shared-manifest change is an optional extra
in `pyproject.toml`:

```toml
[project.optional-dependencies]
cloud-r2 = ["boto3>=1.35,<2.0"]
```

Then run `uv lock` and commit the resulting `uv.lock` update. Expected lock diff:
only the `sahayak` package's optional-dependencies list and metadata
`requires-dist` gain the `boto3` entry (marker `extra == 'cloud-r2'`); no new
package resolution is expected because the lock already pins boto3/botocore
1.44.23, s3transfer 0.19.3, and jmespath 1.1.0. Deployment installs that want
the live adapter use `uv sync --extra cloud-r2` or
`pip install -e ".[cloud-r2]"`. If the SDK is missing anyway, the adapter fails
with `SdkUnavailableError` and does not affect disabled/local operation.

## Owner setup runbook (external/account steps — not performed here)

Do these only with owner authority. Costs/eligibility must be checked against
the provider's current terms; no paid resource is created by this repository.

1. **Account/bucket (owner action; may require signup/billing eligibility).**
   In the owner's Cloudflare dashboard, enable R2 for the account if required,
   then create a dedicated private bucket for Sahayak artifacts. Note its name
   and the account's S3 API endpoint (root `https://...` URL from the dashboard).
2. **Scoped token (owner action).** Create an R2 API token restricted to that
   one bucket with Object Read & Write access only. Do not use an account-wide,
   admin, or Workers deployment token. Record the access key ID and secret in
   the deployment secret store/systemd environment; never commit, paste, or
   archive them.
3. **Exposure (no work needed).** Keep the bucket private. No public bucket
   access, custom domain, CORS rule, or browser access is required; all access
   is server-side via the S3 API. The bucket's `/tasks/` prefix can be listed in
   the dashboard when recovering a slug.
4. **Secret environment (owner action).** Copy the names from
   `deploy/cloud/r2/r2.env.example` into the deployment environment, set
   endpoint/bucket/region/credentials, keep the prefix default, and leave
   `SAHAYAK_R2_ENABLED=false` until the owner approves enabling. Enabling is
   an explicit switch; no code edit is needed.
5. **Dependency install (owner-approved deployment step).** Ensure the optional
   `cloud-r2` extra is installed (or boto3 is otherwise present) and restart the
   service through the normal owner-approved deployment procedure.

## Recovery and verification

All commands are offline-safe except for the explicitly configured S3 API calls
to the owner bucket. The CLI reads only `SAHAYAK_R2_*` process environment
variables and prints no credentials.

1. **If the task slug is known** (for example from a DB/message history or
   previous logs), verify without writing:

   ```bash
   python -m apps.cloud_artifacts verify --task-slug <slug>
   ```

   This validates the remote manifest, every artifact size/SHA-256/content type,
   and reports counts. If the slug is unknown, list `<prefix>/tasks/` in the
   private bucket through the provider console; each task prefix contains
   `manifest.json`.
2. **Restore after VPS replacement:**

   ```bash
   python -m apps.cloud_artifacts restore --task-slug <slug> --results-dir data/agent-tasks
   ```

   The command refuses to overwrite an existing `data/agent-tasks/<slug>`. It
   downloads and verifies every artifact, writes a new local `manifest.json`
   with absolute paths under the new results directory (same `ok`, `summary`,
   `spend`, artifact sizes/SHA-256), and exits non-zero if any check fails. A
   failure leaves no target directory or staging residue. It does not send
   Telegram messages; after checking the files/manifest, use the existing
   accepted delivery path if the owner wants documents delivered.
3. **Optionally archive/backfill an existing local task** after enabling:

   ```bash
   python -m apps.cloud_artifacts persist --task-dir data/agent-tasks/<slug>
   ```

   This uploads artifacts first and the manifest last; repeating it with
   unchanged content performs no new PUTs. Exit code `2` with a message means
   storage is disabled (nothing was uploaded); exit code `1` is an explicit
   failure (see the safe error code and `ambiguous` flag — retry is idempotent).
4. **Inspect the remote result.** Confirm `<prefix>/tasks/<slug>/manifest.json`
   exists and its listed artifacts match the local task files. The manifest is
   the recovery index; no credential or secret read is needed for this check.

## Local verification

`tests/test_phase06_r2.py` is fully offline: it uses an in-memory transport and
injected fake boto3 client/modules, covering disabled mode/lazy imports, config
and key validation, upload/download round trips, checksum mismatch, bounded
sizes, retries, ambiguous outcomes, idempotence, malformed/malicious manifests,
recovery cleanup, error redaction, and CLI-facing helper behavior. The CLI was
not run against any real provider endpoint.
