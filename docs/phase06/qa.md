# Phase 6 deployment QA — local acceptance harness

**Scope:** independent, disposable local QA for the Phase 6 release root. The
harness is read-only toward the release tree; it writes only into a caller-
supplied **new empty** `--work-dir` outside the release root. It never reads real
`.env`, token, active ledger, credential, or production DB files, and never sends
Telegram, LLM/provider, R2, Beacon, or Cloudflare traffic (Python audit hook
blocks socket DNS/connect in dynamic probes; fake transports only).

## Files

| Path | Purpose |
|---|---|
| `deploy/cloud/qa/run_local_acceptance.py` | CLI: `--release-root`, new empty `--work-dir`, `--python`, optional `--accepted-ref`, `--evidence-dir`, `--inference-evidence`, `--only-gates` |
| `deploy/cloud/qa/qa_common.py` | safe path validation, sensitive-file exclusion, redaction, discovery, subprocess env scrubbing |
| `deploy/cloud/qa/static_gates.py` | black-box/static gates + orchestration (systemd and Railway deployment discovery) |
| `deploy/cloud/qa/evidence.py` | strict cloud-only evidence validators (Token Harbor, Telegram, artifacts, website, schedules, persistence, backups, recovery, laptop-off cutover) |
| `deploy/cloud/qa/dynamic_probes.py` | isolated temporary-DB probes, fake runner/fixtures, disabled-entrypoint probes, disposable backup/restore rehearsal |
| `deploy/cloud/qa/migration_rehearsal.py` | disposable cutover rehearsal (fresh copy, ledger/marker pairing, rollback checkpoint) |
| `deploy/cloud/qa/probes/linux_single_instance_probe.py` | repeatable POSIX cross-process lock contention + crash-reacquire probe |
| `tests/phase06_qa/fixture_builder.py` | synthetic valid fixture (Phase 5 base copy + Phase 6 overlays) |
| `tests/phase06_qa/test_qa_harness.py` | self-tests with synthetic valid/invalid fixtures, redaction/path safety, cloud-evidence validation |

Outputs: `<work-dir>/acceptance-results.json` (schema `sahayak.phase06.qa.v1`),
probe result files under `<work-dir>/_probes/`, and fixtures under the work dir.
Every gate reports explicit `PASS` / `FAIL` checks; cloud-only gates without
supplied evidence and the Windows-host Linux probe gate are explicit `UNTESTED`
statuses (never silent skips). Exit codes: `0` all executed gates pass, `2` any
gate FAIL, `3` invalid invocation/unsafe path.

## Commands

Self-tests (uses the coordinator-provided interpreter; no repo venv is created):

```bash
cd "C:/Users/ASUS OLED/projects/sahayak-phase06"
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/phase06_qa/test_qa_harness.py -p no:cacheprovider
```

Optional Cloudflare public-site gateway tests (offline, mocked Worker):

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_cloudflare_services.py -p no:cacheprovider
```

Local acceptance run (work directory must be new and empty):

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  deploy/cloud/qa/run_local_acceptance.py \
  --release-root "<release-root>" \
  --work-dir "<new-empty-temp-dir-outside-release-root>" \
  --python "C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  --accepted-ref "<accepted-tag-or-commit>" \
  --evidence-dir "<dir-with-optional-cloud-evidence-json>"   # optional; omit -> cloud gates UNTESTED
```

`--work-dir` must not exist with contents and must be outside the release root.
`--vps-evidence` is a deprecated alias for `--inference-evidence`; the old
VPS/Ollama-only schema is no longer accepted. If the integrated tree has
uncommitted tracked changes or unaccepted untracked files outside
`deploy/cloud/qa/`, `tests/phase06_qa/`, `docs/phase06/qa.md`,
`source_identity` fails by design (accepted source must be a reproducible commit).

### Asset discovery expectations for integration

Phase 6 deployment assets are discovered under `deploy/cloud/**` (excluding
`deploy/cloud/qa/`), `deploy/railway/**` (e.g. `entrypoint.sh`, root
`railway.json`/`railway.toml` if present), and systemd `*.service`/`*.timer`
units anywhere outside dev paths; base Phase 5 deploy assets
(`deploy/phase05-acceptance/`, `deploy/hermes-phase05/`,
`deploy/start_bridge.ps1`) are inspected only as worker identity/plugin evidence,
not as Phase 6 deployment satisfaction. Railway files are optional in discovery:
if they are present their static safety is validated, they are not required when
a systemd deployment is supplied.

- Persistent storage: systemd `StateDirectory=` / `ReadWritePaths=` /
  `WorkingDirectory=` or compose/volume declarations, or Railway absolute
  persistent root (`/data/sahayak` via `SAHAYAK_DATA_ROOT`), plus deployment
  references to SQLite DB (`DATABASE_URL=sqlite+aiosqlite...` or `sahayak.db`),
  `skills_repo`/skills path, `SAHAYAK_TASK_RESULTS_DIR`/agent-tasks, and
  budget/ledger path (`llm_budget_state` / `daily_budget` /
  `SAHAYAK_BRIDGE_LEDGER`). Memory/RAG/outbox are verified in the SQLite schema
  and covered by the declared persistent DB path. `/tmp`, `/run`, `/dev/shm`,
  `tmpfs` for these stores fail.
- Restart/recovery: a systemd `.service` whose `ExecStart` launches
  `apps.run_lite`, `Restart=always|on-failure`, `WantedBy=` (or `systemctl
  enable`), and stale `sahayak.lock` recovery (release `flock`/`fcntl` support or
  deployment helper verifying dead PID), **or** a safe Railway single-process
  entrypoint (`apps.run_lite`, inline queue, polling, absolute persistent data
  root, `--check-lock` and persistence-audit preflight, backup/status
  subcommands, no placeholders; optional Railway config restart policy if a
  config file exists).
- Backup/rollback: deploy/cloud script(s) using SQLite online backup / `.backup`
  + `integrity_check`, configurable paths, covering the persistent data
  root/stores; rollback/rehearsal script restoring into a temporary/disposable
  target with integrity verification, never auto-destroying/overwriting live
  state (including `shutil.copy` to a fixed live DB path); harness also runs its
  own disposable backup/integrity/restore rehearsal on a release-schema temp DB.
- Hermes worker: rootless Dockerfile/checkpoint image identity (sha256 image ID
  and base image match `FROM`, final `USER` non-root `10001:10001`),
  compose/script internal-only network (`internal: true`/`--internal`, no
  host/default network, no published ports, no privileged/docker.sock), no
  upstream provider keys in worker scope, only `SAHAYAK_BRIDGE_TOKEN`, no
  fallback models/providers, no upstream provider URLs.
- R2: implementation/config asset present with explicit disabled default
  (`R2_ENABLED=false` or `r2_enabled: bool = False`), no deployment enablement,
  network calls guarded by the enabled flag (no top-level network call), and
  disabled settings/import probe makes zero network calls.
- Optional Beacon/Cloudflare publishing: integrations discovered only if
  assets are present; when present they must be disabled by default, make no
  network call when disabled, and contain no secret-shaped values in settings or
  templates. Cloudflare publishing reuses the existing R2 store and is not
  required for R2 acceptance.
- Scheduler: non-stub implementation in `core/scheduler/` (or `*scheduler*.py`)
  using durable DB/`schedules` persistence (not dict/list only), due/claim/last-
  run fields, wired into runtime or deployment timer; `schedules` row survives
  DB reopen.
- Outbox: static conditional `pending -> sending` UPDATE with `rowcount == 1` +
  `locked_until`; dynamic concurrent dispatch sends exactly once and expired
  `sending` lease recovers once.
- Rolling daily budget: rolling-window ledger (`rolling_window_seconds`) + 24h
  daily config; fresh instance retains usage and rejects cap renewal; capacity
  returns only as events age out; no deployment/launcher delete/truncate/mint/
  renew of ledger.

## Acceptance matrix

Cloud-only gates execute local static/dynamic checks first, then remain
**UNTESTED** unless exact structured cloud evidence is supplied in
`--evidence-dir` (or `--inference-evidence` for the inference gate). They never
pass on FakeLLM, mock transports, deterministic replies, a different provider,
or missing laptop-off proof.

| Gate id | Requirement | Layer | Local status without cloud evidence |
|---|---|---|---|
| `source_identity` | Accepted tag/commit match, clean tracked tree, no unaccepted untracked files | static | PASS when accepted ref supplied |
| `release_hygiene` | No `.env` files (except `*.env.example`), key/credential/DB/runtime-state files, escaping symlinks, hardcoded secrets, or non-placeholder secret assignments | static | PASS |
| `runtime_topology` | `run_lite.lite_settings()` resolves SQLite+InlineQueue+polling; no deployment override to Postgres/Redis/arq/webhook or legacy services | static+dynamic | PASS |
| `persistent_paths` | Runtime stores file-backed; persistent deployment mapping for DB, memory, RAG, skills, artifacts, outbox, budget; no ephemeral `/tmp`/tmpfs; Railway volume/preflight when Railway files exist | static+dynamic | PASS |
| `restart_recovery_units` | systemd runtime unit or safe Railway single-process entrypoint; auto-restart, boot enable/platform restart, stale-lock recovery | static | PASS |
| `backup_rollback_rehearsal` | Online SQLite backup + integrity + configurable paths + persistent-state coverage; disposable rollback/rehearsal asset; live-state safety; independent disposable rehearsal | static+dynamic | PASS |
| `hermes_worker_isolation` | Rootless worker image, internal-only network, no upstream key, scoped bridge token, no fallback provider/model, no upstream URL | static | PASS |
| `r2_optional` | Primary required Cloudflare R2 artifact integration: disabled by default, guarded network operations, disabled probe no network | static+dynamic | PASS |
| `scheduler_durability` | Non-stub durable DB-backed scheduler, due/claim/last-run fields, wired, durable across reopen | static+dynamic | PASS |
| `claim_based_outbox` | Conditional claim with rowcount guard, expired lease recovery, concurrent exactly-once | static+dynamic | PASS |
| `rolling_daily_budget` | Rolling-window implementation + 24h config, no renewal/deletion, retained usage across restart | static+dynamic | PASS |
| `e2e_telegram_fake_transports` | Temp DB, fake Telegram/runner; deterministic chat reply + task ack/summary/artifact, hash match, outbox sent, zero network | dynamic | PASS (fake transports only) |
| `optional_integrations` | Beacon/Cloudflare optional assets (if present) disabled by default, no network when disabled, no secrets; no mandatory local Ollama; provider independence | static+dynamic | PASS |
| `cloud_inference_real` | Real normal chat through Token Harbor (provider=`tokenharbor`, real model evidence, positive usage) via `normal_chat` and/or `hermes_real_inference`; fake/deterministic/ollama/local-Ollama-dependent evidence rejected | static + cloud evidence | UNTESTED locally until exact `sahayak.phase06.cloud_inference.v1` evidence supplied |
| `cloud_compute_deployment` | Real cloud account execution (e.g. Railway service/region, free-first or owner-approved billing, active runtime+bridge services, health check, polling) | cloud evidence | UNTESTED locally until exact evidence supplied |
| `telegram_lifecycle` | Real Telegram getMe/polling/single-instance/outbox/owner allowlist/real non-FakeLLM reply | local static + cloud evidence | UNTESTED |
| `artifact_delivery` | Real Telegram document delivery, manifest/artifact sha256, task slug hash, timestamp | local static + cloud evidence | UNTESTED |
| `website_publishing` | Real public HTTPS publish (Beacon or other provider), HTTP 200, content sha256, DNS/TLS, no secrets | cloud evidence | UNTESTED |
| `scheduled_tasks` | Real cloud scheduled trigger, durable occurrence across restart, duplicate suppression, owner Telegram delivery, non-FakeLLM reply | local static+dynamic + cloud evidence | UNTESTED |
| `memory_skills_restart_persistence` | Real cloud restart; memory facts/episodes/chunks + procedural skill survive with counts, DB integrity, skill file sha256 unchanged | local dynamic + cloud evidence | UNTESTED |
| `backups_security` | Real cloud backup outside data root, integrity + restore rehearsal, ledger/marker exact bytes/no renewal, no credentials | local static+dynamic + cloud evidence | UNTESTED |
| `automatic_recovery` | Real cloud restart auto-recovery, outbox drain, single-instance, boot/redeploy recovery, downtime | local static + cloud evidence | UNTESTED |
| `migration_cutover` | Laptop-off production cutover, fresh copy + rollback checkpoint, ledger/marker pairing, cloud runtime + Telegram polling + single instance after laptop off, post-cutover Token Harbor reply | local static+dynamic + cloud evidence | UNTESTED locally until exact cutover evidence with laptop-off proof is supplied |
| `linux_single_instance_lock_probe` | POSIX cross-process lock contention refused; crashed child reacquired | linux only | UNTESTED on Windows host; repeatable probe script provided |

## Explicit cloud-only distinction (Railway + Token Harbor)

Local tests use FakeLLM and fake transports only to prove plumbing. Deployment
readiness requires externally executed real evidence. The required inference
path is **Token Harbor** (cloud provider), not a mandatory local Ollama: supply
`--inference-evidence` JSON with schema `sahayak.phase06.cloud_inference.v1`,
`environment: "cloud"`, `source_commit` matching release HEAD, `paths` containing
`normal_chat` and/or `hermes_real_inference`, `provider: "tokenharbor"`,
`real_inference: true`, `fake_llm_used: false`, `deterministic_fallback_used:
false`, non-fake/provided `model` matching `model_evidence.model_observed` from
an accepted response source, positive input/output token usage,
`local_ollama_used: false`, `local_ollama_required: false`, non-fake
`reply_text`, and `request_id`. The harness rejects FakeLLM, deterministic
replies, unknown/ollama models, provider mismatches, or missing evidence.

Other cloud gates likewise accept only exact structured evidence (see
`deploy/cloud/qa/evidence.py`): real Telegram lifecycle, real artifact delivery,
Beacon/HTTPS website publishing, persistent memory/skills across restart,
scheduled automation, backups/security, automatic recovery, and laptop-off
cutover (`sahayak.phase06.cutover_evidence.v1` with `laptop_off: true` and
timestamps, cloud runtime/Telegram/single-instance active after laptop off,
post-cutover real Token Harbor reply). Without those files those gates stay
explicit `UNTESTED` and `deployment_readiness` is not claimed as ready. No cloud
evidence has been executed or fabricated by this repository's local QA run.

## Linux lock probe evidence (accurate labeling)

The repeatable script `deploy/cloud/qa/probes/linux_single_instance_probe.py`
runs two processes against the release's
`apps.run_lite.acquire_single_instance_lock` and simulates an abrupt `os._exit`
crash. On Windows it is not run (explicit `UNTESTED`); it can be run on a Linux
target:

```bash
python3 deploy/cloud/qa/probes/linux_single_instance_probe.py \
  --release-root "<release-root>" --work-dir "<new-empty-dir>" --out probe.json
```

Prior coordinator-reported Linux probe results are not re-executed or claimed by
this harness on Windows. Actual systemd/Railway runtime behavior, rootless
Docker image build/run, real Telegram/Token Harbor/Beacon/Cloudflare traffic, and
production cutover remain untested until executed on the cloud target.

## Known limitations / blockers

- Cloud-only gates remain `UNTESTED` locally: no real Railway deployment,
  Token Harbor inference, Telegram, artifact delivery, website publishing,
  restart-persistence, scheduled-trigger, backup, recovery, or laptop-off cutover
  evidence was supplied or fabricated.
- Optional Cloudflare publishing is implemented as a disabled-by-default public
  static-site gateway reusing existing R2; no Cloudflare account/worker/route
  was deployed by tests, and no Cloudflare credentials exist in the repo.
- Static checks are black-box text/config heuristics; re-run the harness against
  the actual integrated root (and adjust discovery only if layout differs from
  `deploy/cloud/**`, `deploy/railway/**`, or systemd units).
- `--only-gates` is diagnostic; partial runs report `deployment_readiness=PARTIAL`
  and must not be treated as full acceptance.
