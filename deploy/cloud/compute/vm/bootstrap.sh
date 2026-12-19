#!/usr/bin/env bash
# Sahayak Phase 6 portable cloud compute bootstrap for a Linux VM with systemd.
#
# Scope:
#   - provider-agnostic host preparation for the accepted Phase 6 Lite topology:
#     apps.run_lite (SQLite + InlineQueue + Telegram polling) on the host,
#     Docker Engine plus the existing internal proxy Compose stack, and the
#     host-side Hermes worker launcher (docker run/exec).
#   - installs, unchanged, the existing accepted units under deploy/cloud/runtime
#     and deploy/cloud/operations (including any *.service.d drop-ins present).
#   - prepares placeholder-only config templates; it never writes secret values.
#   - never creates, renews, deletes, or rewrites budget/authorization state.
#   - makes no provider API calls and contains no secrets.
#
# Status: offline-validated asset only. Execution on any provider VM is UNTESTED
# until the owner provisions the account/VM and explicitly approves deployment.
#
# Usage:
#   sudo /opt/sahayak/current/deploy/cloud/compute/vm/bootstrap.sh [--dry-run]
#   sudo /opt/sahayak/current/deploy/cloud/compute/vm/bootstrap.sh --activate
#
# The release MUST be staged at /opt/sahayak/current because the accepted
# systemd units hard-code that path.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RELEASE_ROOT="$(cd -- "$SCRIPT_DIR/../../../.." && pwd)"
APP_ROOT="/opt/sahayak/current"
DATA_ROOT="/var/lib/sahayak"
BACKUP_ROOT="/var/lib/sahayak-backups"
CONFIG_DIR="/etc/sahayak"
SERVICE_USER="sahayak"
SERVICE_GROUP="sahayak"
DRY_RUN=0
ACTIVATE=0

REQUIRED_FILES=(
  "apps/run_lite.py"
  "scripts/cloud_ops.py"
  "pyproject.toml"
  "deploy/cloud/hermes/compose.yaml"
  "deploy/cloud/runtime/sahayak-hermes-proxies.service"
  "deploy/cloud/runtime/sahayak-bridge.service"
  "deploy/cloud/runtime/sahayak-lite.service"
  "deploy/cloud/runtime/sahayak.env.example"
  "deploy/cloud/runtime/docker.env.example"
  "deploy/cloud/runtime/hermes-proxy.env.example"
  "deploy/cloud/runtime/bridge.env.example"
  "deploy/cloud/r2/r2.env.example"
  "deploy/cloud/operations/sahayak-backup.service"
  "deploy/cloud/operations/sahayak-backup.timer"
  "deploy/cloud/operations/sahayak-monitor.service"
  "deploy/cloud/operations/sahayak-monitor.timer"
  "deploy/cloud/operations/sahayak-restore-rehearsal.service"
  "deploy/cloud/operations/sahayak-restore-rehearsal.timer"
)

UNIT_FILES=(
  "deploy/cloud/runtime/sahayak-hermes-proxies.service"
  "deploy/cloud/runtime/sahayak-bridge.service"
  "deploy/cloud/runtime/sahayak-lite.service"
  "deploy/cloud/operations/sahayak-backup.service"
  "deploy/cloud/operations/sahayak-backup.timer"
  "deploy/cloud/operations/sahayak-monitor.service"
  "deploy/cloud/operations/sahayak-monitor.timer"
  "deploy/cloud/operations/sahayak-restore-rehearsal.service"
  "deploy/cloud/operations/sahayak-restore-rehearsal.timer"
)

log() {
  printf '[sahayak-compute] %s\n' "$*"
}

die() {
  printf '[sahayak-compute] ERROR: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'USAGE'
Usage: sudo bootstrap.sh [--dry-run] [--activate]

  (no flags)   Prepare the host: create the sahayak user/directories, copy
               placeholder-only /etc/sahayak env templates only when missing,
               install the accepted systemd units/drop-ins, and create the
               runtime virtualenv if missing. Does not start services.

  --activate   After preparation, require filled env files, the worker token
               file, and existing restored persistent state, then daemon-reload
               and enable/start the accepted services and timers. This script
               never creates or modifies budget/authorization state.

  --dry-run    Validate the staged release tree and print intended actions;
               make no changes and require no root.

  -h, --help   Show this help.

The release must be staged at /opt/sahayak/current. Persistent state lives at
/var/lib/sahayak/data (existing verified state must be restored there before
--activate). Provider accounts, persistent volumes, Ollama, the accepted Hermes
worker image, and secret values are owner-only steps; see
docs/phase06/compute-evaluation.md.
USAGE
}

while (($# > 0)); do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --activate) ACTIVATE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1 (use --help)" ;;
  esac
  shift
done

resolve_dir() {
  (cd -- "$1" 2>/dev/null && pwd -P)
}

require_source_tree() {
  [[ -d "$APP_ROOT" ]] || die "release is not staged at $APP_ROOT; stage the approved release there first"
  local app_real release_real
  app_real="$(resolve_dir "$APP_ROOT")" || die "cannot resolve $APP_ROOT"
  release_real="$(resolve_dir "$RELEASE_ROOT")" || die "cannot resolve release root"
  [[ "$app_real" == "$release_real" ]] || die "run this script from the release staged at $APP_ROOT (found $RELEASE_ROOT)"
  local rel
  for rel in "${REQUIRED_FILES[@]}"; do
    [[ -f "$APP_ROOT/$rel" ]] || die "required release file missing: $APP_ROOT/$rel"
  done
}

require_root() {
  [[ "${EUID}" -eq 0 ]] || die "run as root (for example: sudo $0)"
}

require_host_tools() {
  [[ "$(uname -s)" == "Linux" ]] || die "this bootstrap targets a Linux VM"
  [[ -d /run/systemd/system ]] || die "systemd is required (Linux VM with systemd)"
  local cmd
  for cmd in systemctl getent groupadd useradd usermod install find; do
    command -v "$cmd" >/dev/null 2>&1 || die "required host command missing: $cmd"
  done
  command -v docker >/dev/null 2>&1 || die "Docker Engine is required on the host for the accepted Hermes worker launcher"
  docker compose version >/dev/null 2>&1 || die "Docker Compose v2 plugin is required (docker compose)"
  getent group docker >/dev/null || die "docker group missing; install/start Docker Engine first"
  if [[ ! -x "$APP_ROOT/.venv/bin/python" ]]; then
    command -v python3 >/dev/null 2>&1 || die "Python 3.12+ is required to create the runtime virtualenv"
    python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
      || die "Python 3.12+ is required to create the runtime virtualenv"
  fi
}

install_user_and_dirs() {
  if ! getent group "$SERVICE_GROUP" >/dev/null; then
    groupadd --system "$SERVICE_GROUP"
  fi
  if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --gid "$SERVICE_GROUP" --home-dir "$DATA_ROOT" \
      --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  fi
  usermod -aG docker "$SERVICE_USER"

  local path
  for path in "$DATA_ROOT" "$BACKUP_ROOT" "$CONFIG_DIR"; do
    [[ -L "$path" ]] && die "$path must not be a symbolic link"
  done

  install -d -m 0750 -o root -g "$SERVICE_GROUP" "$CONFIG_DIR"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$DATA_ROOT" "$BACKUP_ROOT"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" \
    "$DATA_ROOT/data" \
    "$DATA_ROOT/data/agent-tasks" \
    "$DATA_ROOT/data/hermes-skills" \
    "$DATA_ROOT/data/state" \
    "$DATA_ROOT/data/state/authorization"
  # Existing verified state restored onto the VM must be owned by the runtime
  # user. Ownership only: file contents are never changed here.
  chown -R "$SERVICE_USER:$SERVICE_GROUP" "$DATA_ROOT" "$BACKUP_ROOT"
}

install_env_template() {
  local source="$1"
  local dest="$2"
  [[ -f "$source" ]] || die "placeholder template missing: $source"
  if [[ -e "$dest" || -L "$dest" ]]; then
    log "preserving existing $dest"
    return 0
  fi
  install -m 0640 -o root -g "$SERVICE_GROUP" "$source" "$dest"
  log "installed placeholder template $dest"
}

install_env_templates() {
  install_env_template "$APP_ROOT/deploy/cloud/runtime/sahayak.env.example" "$CONFIG_DIR/sahayak.env"
  install_env_template "$APP_ROOT/deploy/cloud/runtime/docker.env.example" "$CONFIG_DIR/docker.env"
  install_env_template "$APP_ROOT/deploy/cloud/runtime/hermes-proxy.env.example" "$CONFIG_DIR/hermes-proxy.env"
  install_env_template "$APP_ROOT/deploy/cloud/runtime/bridge.env.example" "$CONFIG_DIR/bridge.env"
  install_env_template "$APP_ROOT/deploy/cloud/r2/r2.env.example" "$CONFIG_DIR/r2.env"
  # /etc/sahayak/hermes-worker.token is intentionally not created here: the
  # owner must place the random worker credential (same value as WORKER_TOKEN
  # in hermes-proxy.env) at that path with mode 0640 root:sahayak before
  # --activate. No credential values are generated, read, printed, or copied.
}

install_units() {
  local rel source dest
  for rel in "${UNIT_FILES[@]}"; do
    source="$APP_ROOT/$rel"
    [[ -f "$source" ]] || die "required unit missing: $source"
    dest="/etc/systemd/system/$(basename "$source")"
    install -m 0644 -o root -g root "$source" "$dest"
  done
  # Copy optional drop-ins shipped in the accepted tree without editing them.
  local conf dropin_dir
  while IFS= read -r -d '' conf; do
    dropin_dir="/etc/systemd/system/$(basename "$(dirname "$conf")")"
    install -d -m 0755 -o root -g root "$dropin_dir"
    install -m 0644 -o root -g root "$conf" "$dropin_dir/$(basename "$conf")"
  done < <(find "$APP_ROOT/deploy/cloud/runtime" "$APP_ROOT/deploy/cloud/operations" \
    -type f -path '*.service.d/*.conf' -print0)
}

install_venv() {
  local py="$APP_ROOT/.venv/bin/python"
  if [[ -x "$py" ]]; then
    log "using existing runtime virtualenv $APP_ROOT/.venv"
    return 0
  fi
  log "creating runtime virtualenv and installing the project"
  python3 -m venv "$APP_ROOT/.venv"
  "$py" -m pip install --upgrade pip
  "$py" -m pip install "$APP_ROOT"
  [[ -x "$py" ]] || die "virtualenv creation did not produce $py"
}

verify_state_and_secrets() {
  local data="$DATA_ROOT/data"
  local item
  for item in \
    "$data/sahayak.db" \
    "$data/state/llm_budget_state.json" \
    "$data/state/authorization/daily_budget.json" \
    "$data/state/authorization/daily_budget.auth.json"; do
    [[ -s "$item" && ! -L "$item" ]] || die "required persistent state missing or empty: $item; restore verified Phase 6 state before --activate (this script never creates or modifies budget/authorization state)"
  done
  for item in "$data/agent-tasks" "$data/hermes-skills"; do
    [[ -d "$item" && ! -L "$item" ]] || die "required persistent directory missing: $item"
  done

  local envfile
  for envfile in "$CONFIG_DIR/sahayak.env" "$CONFIG_DIR/bridge.env" "$CONFIG_DIR/hermes-proxy.env"; do
    [[ -f "$envfile" && ! -L "$envfile" ]] || die "config file missing: $envfile"
    if grep -q 'replace-with-' "$envfile"; then
      die "$envfile still contains placeholder values; fill them on this host before --activate"
    fi
  done

  [[ -s "$CONFIG_DIR/hermes-worker.token" && ! -L "$CONFIG_DIR/hermes-worker.token" ]] \
    || die "worker token file missing or empty: $CONFIG_DIR/hermes-worker.token"

  if ! systemctl cat ollama.service >/dev/null 2>&1; then
    log "WARNING: ollama.service not found; the accepted normal-chat path needs host Ollama with gemma3:4b"
  fi
  if command -v docker >/dev/null 2>&1 && ! docker image inspect hermes-worker:zk4417-acceptance >/dev/null 2>&1; then
    log "WARNING: accepted worker image hermes-worker:zk4417-acceptance is not present; Hermes file tasks require the owner-built image for this CPU architecture"
  fi
}

activate_units() {
  systemctl daemon-reload
  systemctl enable --now sahayak-hermes-proxies.service
  systemctl enable --now sahayak-bridge.service
  systemctl enable --now sahayak-lite.service
  systemctl enable --now sahayak-backup.timer sahayak-monitor.timer sahayak-restore-rehearsal.timer
  log "enabled and started accepted Sahayak services and timers"
  log "verify with: systemctl status sahayak-lite.service sahayak-bridge.service sahayak-hermes-proxies.service"
}

log "validating release tree at $APP_ROOT"
require_source_tree

if (( DRY_RUN )); then
  log "dry-run: release tree valid; no changes made"
  log "dry-run: would prepare user/group, persistent directories, placeholder env templates, accepted units/drop-ins, and runtime virtualenv if missing"
  if (( ACTIVATE )); then
    log "dry-run: --activate would verify restored state/secrets and then daemon-reload/enable/start accepted services and timers"
  fi
  exit 0
fi

require_root
require_host_tools
install_user_and_dirs
install_env_templates
install_units
install_venv

if (( ACTIVATE )); then
  verify_state_and_secrets
  activate_units
else
  log "host prepared only; no services started"
  log "next: fill placeholder env files under $CONFIG_DIR on this host, create $CONFIG_DIR/hermes-worker.token, restore verified persistent state under $DATA_ROOT/data, install host Ollama with gemma3:4b and the accepted worker image, then rerun with --activate"
fi
