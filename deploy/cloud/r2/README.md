# R2 artifact archive — owner deployment notes

This directory contains placeholder names only. Implementation and offline
tests are complete in the repository; **account resources are an owner action
and have not been created**.

## Completed locally (no account needed)

- Optional adapter: `core/cloud/`, integration helper/CLI:
  `apps/cloud_artifacts.py`, tests: `tests/test_phase06_r2.py`.
- Disabled by default; no SDK import or network call while disabled.
- Local artifacts/Telegram outbox are untouched; remote restore recreates an
  accepted local task directory only when every checksum matches.

## Owner/account steps (not done; may involve provider signup/billing)

1. In the owner's Cloudflare account, enable R2 for the chosen account if
   required by the current plan (check current eligibility/billing terms).
2. Create a **private** bucket for Sahayak artifacts. No public access, custom
   domain, CORS rule, or Workers binding is required; access is server-side via
   the S3 API.
3. Create an R2 API token **scoped to that one bucket** with Object Read &
   Write permission only. Do not create an account-wide/admin token.
4. Record the S3 endpoint shown for that account (root `https://...` URL) and
   put endpoint/bucket/token values into the deployment secret environment.
   Never commit them, paste them into an issue/chat, or place them in an archive.
5. Copy the variable **names** from `deploy/cloud/r2/r2.env.example`, keep
   `SAHAYAK_R2_ENABLED=false` until the owner approves enabling archival, then
   set it to `true` in that secret environment.

The API token is not needed in any browser; do not add a public bucket policy.

## Dependency requirement (coordinator review)

`boto3==1.44.23` and `botocore==1.44.23` are already present in `uv.lock` as a
transitive dependency of `litellm`, but `boto3` is not a direct project
dependency. The exact minimal shared-manifest change is an optional extra in
`pyproject.toml`:

```toml
[project.optional-dependencies]
cloud-r2 = ["boto3>=1.35,<2.0"]
```

Then run `uv lock` (expected to update only Sahayak's optional-dependencies /
`requires-dist` metadata; the existing pinned boto3/botocore/s3transfer/jmespath
packages should remain unchanged). Install with `uv sync --extra cloud-r2` or
`pip install -e ".[cloud-r2]"`. The adapter imports the SDK lazily and reports
`SdkUnavailableError` if it is absent; it never hand-rolls signing/crypto.

## Verification / recovery after VPS replacement

Run from the repository root with the deployment secret environment loaded.
The CLI reads only `SAHAYAK_R2_*` process environment variables and never prints
credentials.

```bash
# Read-only integrity check (downloads manifest + artifacts and verifies sizes,
# SHA-256 digests, and content types; writes nothing)
python -m apps.cloud_artifacts verify --task-slug <task-slug>

# Recover into a new results directory; refuses to overwrite an existing target
python -m apps.cloud_artifacts restore --task-slug <task-slug> --results-dir data/agent-tasks
```

If the task slug is unknown, list objects in the private bucket's
`<prefix>/tasks/` prefix through the provider console; each task has a
`manifest.json`. After restore, check that
`data/agent-tasks/<task-slug>/manifest.json` exists and its artifact paths are
under the new task directory. Restore does not enqueue Telegram messages; the
existing accepted delivery path remains the only sender.

To archive an existing local task (after owner approval to enable):

```bash
python -m apps.cloud_artifacts persist --task-dir data/agent-tasks/<task-slug>
```

Exit codes: `0` success/verified, `1` explicit failure (see safe error code and
`ambiguous` flag; retry is idempotent), `2` persist called while disabled.

Full design, failure semantics, and env reference:
`docs/phase06/r2-artifacts.md`.
