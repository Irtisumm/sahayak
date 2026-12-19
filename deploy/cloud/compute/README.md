# Portable cloud compute deployment (Phase 6 workstream)

**Status: offline-validated deployment assets only.** No provider account, VM,
container service, persistent volume, or paid resource was created; no provider
API was called; no deployment occurred. Provider-specific execution remains
**UNTESTED** until the owner provisions access and approves deployment.

The provider evaluation and official-doc evidence (accessed 2026-12-15) live in
`docs/phase06/compute-evaluation.md`. This directory contains the portable
Linux-VM systemd deployment assets selected from that evaluation.

## Why a Linux VM with systemd

The accepted Phase 6 runtime is a long-lived host process (`apps.run_lite`:
SQLite + InlineQueue + Telegram polling) plus host-side Docker for the isolated
Hermes worker (`docker run` / `docker exec`) and the internal proxy Compose
stack. That requires:

- an always-on Linux host with systemd and a real Docker Engine daemon;
- persistent disk/state under `/var/lib/sahayak` and `/var/lib/sahayak-backups`;
- local Ollama for the accepted normal-chat path (`ollama_chat/gemma3:4b`).

Container PaaS free tiers evaluated in the doc either sleep after inactivity,
lack persistent disks on free instances, or expose no host Docker daemon
(explicitly on Fly.io, and not documented on Koyeb/Render). Docker-in-Docker or
a mounted Docker socket is not part of the accepted topology and is not
provided here.

## Files

| Path | Purpose |
|---|---|
| `deploy/cloud/compute/vm/bootstrap.sh` | Idempotent root bootstrap for a systemd Linux VM: creates user/dirs, copies placeholder env templates only if missing, installs the existing accepted units/drop-ins unchanged, creates the venv if missing, and with `--activate` verifies restored state/secrets before enabling units. |
| `deploy/cloud/compute/vm/cloud-init.yaml` | Provider-agnostic Ubuntu 24.04 prerequisite cloud-init (Docker Engine, Compose v2, Python 3.12; no secrets, release clone, or app start). |
| `deploy/cloud/compute/providers/oracle/cloud-init.yaml` | Optional Oracle Cloud Always Free A1 prerequisite template with verified limits noted in comments. UNTESTED. |

The bootstrap reuses, and does not edit, the accepted deployment assets:

- `deploy/cloud/runtime/sahayak-lite.service`
- `deploy/cloud/runtime/sahayak-bridge.service`
- `deploy/cloud/runtime/sahayak-hermes-proxies.service`
- `deploy/cloud/operations/sahayak-*.service` and `*.timer`
- `deploy/cloud/runtime/*.env.example`, `deploy/cloud/r2/r2.env.example`
- `deploy/cloud/hermes/compose.yaml`

## Owner deployment sequence (after explicit approval)

1. **Choose a verified provider shape/account.** Only Oracle Cloud Always Free
   A1.Flex (2 OCPU / 12 GB, ARM64, home region) is currently documented as a
   free VM with enough memory for the accepted local `gemma3:4b` path; its
   capacity, idle-reclamation, card/identity, and ARM64 worker-image caveats
   are in the evaluation doc. Other candidates are incompatible or not
   permanent free hosts (see the matrix).
2. **Provision the VM and persistent disk.** Keep the boot/block volume
   persistent; do not place `/var/lib/sahayak` on tmpfs. No inbound application
   ports are needed (Telegram polling, internal-only proxies); restrict SSH to
   the owner. Optional provider cloud-init only installs prerequisites.
3. **Stage the approved release** at `/opt/sahayak/current` (exact path used by
   the accepted units). Ensure the `sahayak` service user can read the release
   and `.venv`.
4. **Restore verified persistent state** into `/var/lib/sahayak/data` from the
   accepted backup procedure (`scripts/cloud_ops.py`). A fresh host needs the
   SQLite DB, `state/llm_budget_state.json`, and the paired
   `state/authorization/daily_budget.json` + `daily_budget.auth.json` before
   activation. This deployment asset never creates, renews, deletes, or
   rewrites budget/authorization state.
5. **Prepare the host as root** (does not start services):
   ```bash
   sudo /opt/sahayak/current/deploy/cloud/compute/vm/bootstrap.sh
   ```
   It preserves existing config files and installs placeholder-only templates
   under `/etc/sahayak` when absent.
6. **Fill secrets on the host only** (never in chat/repo):
   `/etc/sahayak/sahayak.env`, `bridge.env`, `hermes-proxy.env`, optional
   `docker.env`/`r2.env` placeholders, and `/etc/sahayak/hermes-worker.token`
   (same random value as `WORKER_TOKEN`, mode `0640 root:sahayak`). Keep
   `SAHAYAK_R2_ENABLED=false` unless separately approved.
7. **Install host-only runtime pieces:** Ollama with `gemma3:4b` (accepted
   normal-chat path) and the accepted `hermes-worker:zk4417-acceptance` image
   for the VM CPU architecture. These are not in the repo and are owner steps.
8. **Activate after checks pass:**
   ```bash
   sudo /opt/sahayak/current/deploy/cloud/compute/vm/bootstrap.sh --activate
   ```
   The script refuses activation while placeholders remain or required state
   is missing; it prints warnings if Ollama or the worker image is absent.

## Safety notes

- Placeholder-only templates use `replace-with-...`; `--activate` fails if any
  remain in the three required env files.
- No provider CLI/API calls, account creation, disk formatting, firewall edits,
  or secret generation happen in these assets.
- `--dry-run` validates that the release is staged at `/opt/sahayak/current`
  and prints intended actions without making changes.
- Fresh-VM provider execution, rootless Docker behavior, systemd enable/start,
  Ollama performance, and ARM64 Hermes worker execution remain **UNTESTED**
  until executed on an owner-approved provider VM.

## Local validation

```bash
"C:/Users/ASUS OLED/projects/sahayak-phase02/.venv/Scripts/python.exe" \
  -m pytest -q tests/test_phase06_cloud_compute.py -p no:cacheprovider
```
