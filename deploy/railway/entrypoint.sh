#!/bin/sh
# Railway entrypoint for the single-process accepted Lite runtime.
# Persistent volume layout defaults to /data/sahayak; pass absolute overrides.
set -eu
umask 077

log() {
  printf '%s\n' "sahayak-railway: $*" >&2
}

DATA_ROOT="${SAHAYAK_DATA_ROOT:-/data/sahayak}"
case "$DATA_ROOT" in
  /*) ;;
  *)
    log "SAHAYAK_DATA_ROOT must be an absolute persistent path"
    exit 2
    ;;
esac
case "$DATA_ROOT/" in
  *"/../"* | *"/./"*)
    log "SAHAYAK_DATA_ROOT must not contain . or .. path segments"
    exit 2
    ;;
esac
if [ "$DATA_ROOT" = "/" ]; then
  log "SAHAYAK_DATA_ROOT must not be the container root"
  exit 2
fi
while [ "$DATA_ROOT" != "/" ] && [ "${DATA_ROOT%/}" != "$DATA_ROOT" ]; do
  DATA_ROOT="${DATA_ROOT%/}"
done
if [ -L "$DATA_ROOT" ]; then
  log "SAHAYAK_DATA_ROOT must not be a symbolic link"
  exit 2
fi
export SAHAYAK_DATA_ROOT="$DATA_ROOT"

# Railway mounts named volumes root-owned. Repair ownership once as root, then
# re-exec this same entrypoint as the unprivileged runtime user. No application
# code runs as root.
if [ "$(id -u)" = "0" ]; then
  if [ "$DATA_ROOT" != "/data/sahayak" ]; then
    log "root volume initialization is restricted to the /data/sahayak mount"
    exit 2
  fi
  if ! mkdir -p "$DATA_ROOT" || ! chown 10001:10001 "$DATA_ROOT"; then
    log "failed to prepare volume ownership for UID/GID 10001"
    exit 2
  fi
  if ! find -P "$DATA_ROOT" -xdev -mindepth 1 ! -type l \
    -exec chown 10001:10001 -- {} +; then
    log "failed to repair volume file ownership without following symlinks"
    exit 2
  fi
  if ! command -v setpriv >/dev/null 2>&1; then
    log "setpriv is required to drop root privileges"
    exit 2
  fi
  HOME=/run/sahayak
  export HOME
  exec setpriv --reuid=10001 --regid=10001 --clear-groups "$0" "$@"
fi

if [ -z "${SAHAYAK_APP_DIR:-}" ]; then
  if [ -d "$PWD/apps" ]; then
    APP_DIR="$PWD"
  else
    APP_DIR=$(CDPATH= cd "$(dirname "$0")/../.." && pwd)
  fi
else
  APP_DIR="$SAHAYAK_APP_DIR"
fi
case "$APP_DIR" in
  /*) ;;
  *)
    log "SAHAYAK_APP_DIR must be an absolute path"
    exit 2
    ;;
esac
cd "$APP_DIR"
export PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1

if [ $# -gt 0 ]; then
  case "$1" in
    backup)
      BACKUP_DIR="${SAHAYAK_BACKUP_DIR:-$(dirname "$DATA_ROOT")/$(basename "$DATA_ROOT")-backups}"
      case "$BACKUP_DIR" in
        /*) ;;
        *)
          log "SAHAYAK_BACKUP_DIR must be an absolute persistent path"
          exit 2
          ;;
      esac
      case "$BACKUP_DIR/" in
        *"/../"* | *"/./"*)
          log "SAHAYAK_BACKUP_DIR must not contain . or .. path segments"
          exit 2
          ;;
      esac
      if ! mkdir -p "$DATA_ROOT" "$BACKUP_DIR"; then
        log "failed to prepare backup directories"
        exit 2
      fi
      exec python "$APP_DIR/scripts/cloud_ops.py" backup \
        --data-root "$DATA_ROOT" --backup-dir "$BACKUP_DIR"
      ;;
    status)
      exec python "$APP_DIR/scripts/cloud_ops.py" status \
        --data-root "$DATA_ROOT" \
        --status-file "$DATA_ROOT/runtime-status.json"
      ;;
    *)
      log "unsupported argument (use no argument, backup, or status)"
      exit 2
      ;;
  esac
fi

is_bad_env_value() {
  value=$1
  compact=$(printf '%s' "$value" | tr -d '[:space:]')
  [ -n "$compact" ] || return 0
  case "$compact" in
    *'<'*'>'*) return 0 ;;
  esac
  lowered=$(printf '%s' "$compact" | tr '[:upper:]' '[:lower:]')
  case "$lowered" in
    replace-with* | *replace-with* | replace_with* | *replace_with* | \
      replace-me* | *replace-me* | replace_me* | *replace_me* | \
      change-me* | *change-me* | changeme* | *changeme* | \
      placeholder* | *placeholder* | your-* | *your-* | \
      todo* | *todo* | example-* | *example-* | xxx*)
      return 0
      ;;
  esac
  return 1
}

require_env_value() {
  name=$1
  value=$2
  if is_bad_env_value "$value"; then
    log "required environment variable is missing or still a placeholder: $name"
    exit 2
  fi
}

normalize_bool() {
  name=$1
  default=$2
  raw=$3
  compact=$(printf '%s' "$raw" | tr -d '[:space:]')
  if [ -z "$compact" ]; then
    compact=$default
  fi
  lowered=$(printf '%s' "$compact" | tr '[:upper:]' '[:lower:]')
  case "$lowered" in
    true | 1 | yes | on) printf 'true' ;;
    false | 0 | no | off) printf 'false' ;;
    *)
      log "$name must be true or false"
      exit 2
      ;;
  esac
}

require_persistent_path() {
  name=$1
  value=$2
  case "$value" in
    /*) ;;
    *)
      log "$name must be an absolute persistent path"
      exit 2
      ;;
  esac
  case "$value/" in
    *"/../"* | *"/./"*)
      log "$name must not contain . or .. path segments"
      exit 2
      ;;
  esac
  case "$value" in
    "$DATA_ROOT" | "$DATA_ROOT"/*) ;;
    *)
      log "$name must stay under SAHAYAK_DATA_ROOT"
      exit 2
      ;;
  esac
}

require_env_value TELEGRAM_BOT_TOKEN "${TELEGRAM_BOT_TOKEN:-}"
require_env_value OWNER_TELEGRAM_ID "${OWNER_TELEGRAM_ID:-}"
require_env_value MASTER_ENCRYPTION_KEY "${MASTER_ENCRYPTION_KEY:-}"

case "${QUEUE_BACKEND:-inline}" in
  inline) export QUEUE_BACKEND=inline ;;
  *)
    log "QUEUE_BACKEND must remain inline for the Lite runtime"
    exit 2
    ;;
esac
case "${TELEGRAM_MODE:-polling}" in
  polling) export TELEGRAM_MODE=polling ;;
  *)
    log "TELEGRAM_MODE must remain polling for the Lite runtime"
    exit 2
    ;;
esac
: "${SAHAYAK_SCHEDULER_ENABLED:=true}"
export SAHAYAK_SCHEDULER_ENABLED

BRIDGE_ENABLED=$(normalize_bool SAHAYAK_BRIDGE_ENABLED true "${SAHAYAK_BRIDGE_ENABLED:-}")
PROXY_ENABLED=$(normalize_bool SAHAYAK_WORKER_PROXY_ENABLED false "${SAHAYAK_WORKER_PROXY_ENABLED:-}")
export SAHAYAK_BRIDGE_ENABLED="$BRIDGE_ENABLED"
export SAHAYAK_WORKER_PROXY_ENABLED="$PROXY_ENABLED"

RUNTIME_DATA_DIR="${SAHAYAK_LITE_DATA_DIR:-$DATA_ROOT}"
: "${SAHAYAK_TASK_RESULTS_DIR:=$DATA_ROOT/agent-tasks}"
: "${SAHAYAK_TASK_SKILLS_DIR:=$DATA_ROOT/hermes-skills}"
: "${LLM_BUDGET_STATE_PATH:=$DATA_ROOT/state/llm_budget_state.json}"
: "${SAHAYAK_TASK_LEDGER:=$DATA_ROOT/state/authorization/daily_budget.json}"

require_persistent_path SAHAYAK_LITE_DATA_DIR "$RUNTIME_DATA_DIR"
require_persistent_path SAHAYAK_TASK_RESULTS_DIR "$SAHAYAK_TASK_RESULTS_DIR"
require_persistent_path SAHAYAK_TASK_SKILLS_DIR "$SAHAYAK_TASK_SKILLS_DIR"
require_persistent_path LLM_BUDGET_STATE_PATH "$LLM_BUDGET_STATE_PATH"
require_persistent_path SAHAYAK_TASK_LEDGER "$SAHAYAK_TASK_LEDGER"
export SAHAYAK_LITE_DATA_DIR="$RUNTIME_DATA_DIR"
export SAHAYAK_TASK_RESULTS_DIR SAHAYAK_TASK_SKILLS_DIR
export LLM_BUDGET_STATE_PATH SAHAYAK_TASK_LEDGER

DATABASE_URL="${DATABASE_URL:-}"
if [ -z "$DATABASE_URL" ]; then
  DB_PATH="$RUNTIME_DATA_DIR/sahayak.db"
  DATABASE_URL="sqlite+aiosqlite:///$DB_PATH"
else
  case "$DATABASE_URL" in
    sqlite+aiosqlite:///*)
      DB_PATH="${DATABASE_URL#sqlite+aiosqlite:///}"
      ;;
    *)
      log "DATABASE_URL must be an absolute sqlite+aiosqlite URL for the Lite runtime"
      exit 2
      ;;
  esac
  case "$DB_PATH" in
    *'?'* | *'#'*)
      log "DATABASE_URL query parameters or fragments are not supported by the Lite preflight"
      exit 2
      ;;
  esac
fi
require_persistent_path DATABASE_URL "$DB_PATH"
export DATABASE_URL

if ! mkdir -p "$DATA_ROOT" "$DATA_ROOT/state" "$DATA_ROOT/state/authorization" \
  "$DATA_ROOT/agent-tasks" "$DATA_ROOT/hermes-skills" \
  "$RUNTIME_DATA_DIR" "$SAHAYAK_TASK_RESULTS_DIR" "$SAHAYAK_TASK_SKILLS_DIR" \
  "$(dirname "$LLM_BUDGET_STATE_PATH")" "$(dirname "$SAHAYAK_TASK_LEDGER")" \
  "$(dirname "$DB_PATH")"; then
  log "failed to prepare persistent runtime directories"
  exit 2
fi

if [ -L "$DB_PATH" ]; then
  log "refusing a symbolic-link SQLite database path"
  exit 2
fi
if [ -f "$DB_PATH" ]; then
  log "running persistence audit on the existing SQLite database"
  if ! python -m apps.persistence_audit --database "$DB_PATH" >&2; then
    log "persistence audit refused unsafe state; preserving the database"
    exit 2
  fi
else
  log "database not initialized yet; first-boot schema creation will run"
fi

if [ "$BRIDGE_ENABLED" = "true" ]; then
  require_env_value SAHAYAK_BRIDGE_TOKEN "${SAHAYAK_BRIDGE_TOKEN:-}"
  require_env_value TOKEN_HARBOR_API_KEY "${TOKEN_HARBOR_API_KEY:-}"
  if [ "$SAHAYAK_BRIDGE_TOKEN" = "$TOKEN_HARBOR_API_KEY" ]; then
    log "SAHAYAK_BRIDGE_TOKEN must differ from TOKEN_HARBOR_API_KEY"
    exit 2
  fi
  : "${SAHAYAK_BRIDGE_LEDGER:=$SAHAYAK_TASK_LEDGER}"
  : "${SAHAYAK_BRIDGE_VISIBLE_MODEL:=sahayak-qwen37-flash}"
  require_persistent_path SAHAYAK_BRIDGE_LEDGER "$SAHAYAK_BRIDGE_LEDGER"
  case "$SAHAYAK_BRIDGE_LEDGER" in
    *.json)
      LEDGER_MARKER="${SAHAYAK_BRIDGE_LEDGER%.json}.auth.json"
      ;;
    *)
      log "SAHAYAK_BRIDGE_LEDGER must be an absolute .json path"
      exit 2
      ;;
  esac
  if [ ! -f "$SAHAYAK_BRIDGE_LEDGER" ] || [ ! -f "$LEDGER_MARKER" ]; then
    log "authorization ledger or matching marker missing; upload both unchanged before start"
    exit 2
  fi
  if ! python "$APP_DIR/scripts/cloud_ops.py" validate-auth-pair \
    --ledger "$SAHAYAK_BRIDGE_LEDGER" --marker "$LEDGER_MARKER" >&2; then
    log "authorization ledger or marker invalid; preserving both unchanged"
    exit 2
  fi
  if [ "$SAHAYAK_BRIDGE_LEDGER" != "$SAHAYAK_TASK_LEDGER" ]; then
    log "bridge ledger and Hermes task ledger must reference the same rolling authorization file"
    exit 2
  fi
  : "${LLM_MODEL_CLOUD:=openai/sahayak-qwen37-flash}"
  : "${LLM_ALLOW_CLOUD:=true}"
  export SAHAYAK_BRIDGE_LEDGER SAHAYAK_BRIDGE_VISIBLE_MODEL
  export LLM_MODEL_CLOUD LLM_ALLOW_CLOUD
fi

if [ "$PROXY_ENABLED" = "true" ]; then
  if [ "$BRIDGE_ENABLED" != "true" ]; then
    log "worker proxy requires SAHAYAK_BRIDGE_ENABLED=true"
    exit 2
  fi
  require_env_value SAHAYAK_WORKER_PROXY_TOKEN "${SAHAYAK_WORKER_PROXY_TOKEN:-}"
  if [ "$SAHAYAK_WORKER_PROXY_TOKEN" = "$SAHAYAK_BRIDGE_TOKEN" ]; then
    log "worker proxy token must differ from the upstream bridge token"
    exit 2
  fi
  if [ -z "${SAHAYAK_TASK_BRIDGE_URL:-}" ]; then
    if [ -n "${RAILWAY_PRIVATE_DOMAIN:-}" ]; then
      SAHAYAK_TASK_BRIDGE_URL="http://${RAILWAY_PRIVATE_DOMAIN}:8791/v1"
      export SAHAYAK_TASK_BRIDGE_URL
    else
      log "SAHAYAK_TASK_BRIDGE_URL or RAILWAY_PRIVATE_DOMAIN is required"
      exit 2
    fi
  fi
  if [ -z "${SAHAYAK_RAILWAY_PROJECT_ID:-}" ] && [ -n "${RAILWAY_PROJECT_ID:-}" ]; then
    SAHAYAK_RAILWAY_PROJECT_ID="$RAILWAY_PROJECT_ID"
    export SAHAYAK_RAILWAY_PROJECT_ID
  fi
  if [ -z "${SAHAYAK_RAILWAY_ENVIRONMENT_ID:-}" ] && [ -n "${RAILWAY_ENVIRONMENT_ID:-}" ]; then
    SAHAYAK_RAILWAY_ENVIRONMENT_ID="$RAILWAY_ENVIRONMENT_ID"
    export SAHAYAK_RAILWAY_ENVIRONMENT_ID
  fi
  require_env_value SAHAYAK_RAILWAY_PROJECT_ID "${SAHAYAK_RAILWAY_PROJECT_ID:-}"
  require_env_value SAHAYAK_RAILWAY_ENVIRONMENT_ID "${SAHAYAK_RAILWAY_ENVIRONMENT_ID:-}"
  : "${SAHAYAK_BRIDGE_TOKEN_FILE:=/run/sahayak/hermes-worker.token}"
  case "$SAHAYAK_BRIDGE_TOKEN_FILE" in
    /*) ;;
    *)
      log "SAHAYAK_BRIDGE_TOKEN_FILE must be an absolute ephemeral path"
      exit 2
      ;;
  esac
  case "$SAHAYAK_BRIDGE_TOKEN_FILE/" in
    *"/../"* | *"/./"*)
      log "SAHAYAK_BRIDGE_TOKEN_FILE must not contain . or .. path segments"
      exit 2
      ;;
  esac
  case "$SAHAYAK_BRIDGE_TOKEN_FILE" in
    "$DATA_ROOT" | "$DATA_ROOT"/*)
      log "SAHAYAK_BRIDGE_TOKEN_FILE must stay outside persistent data root"
      exit 2
      ;;
  esac
  TOKEN_DIR=$(dirname "$SAHAYAK_BRIDGE_TOKEN_FILE")
  if ! mkdir -p "$TOKEN_DIR" || ! chmod 700 "$TOKEN_DIR"; then
    log "failed to prepare ephemeral worker token directory"
    exit 2
  fi
  rm -rf "$TOKEN_DIR"/.sandbox-env-* 2>/dev/null || true
  if [ -L "$SAHAYAK_BRIDGE_TOKEN_FILE" ]; then
    log "refusing a symbolic-link worker token file"
    exit 2
  fi
  printf '%s' "$SAHAYAK_WORKER_PROXY_TOKEN" > "$SAHAYAK_BRIDGE_TOKEN_FILE"
  chmod 600 "$SAHAYAK_BRIDGE_TOKEN_FILE"
  if [ -n "${RAILWAY_TOKEN:-}" ]; then
    require_env_value RAILWAY_TOKEN "${RAILWAY_TOKEN:-}"
  elif [ -n "${RAILWAY_API_TOKEN:-}" ]; then
    require_env_value RAILWAY_API_TOKEN "${RAILWAY_API_TOKEN:-}"
  else
    log "RAILWAY_TOKEN or RAILWAY_API_TOKEN is required for Sandbox task execution"
    exit 2
  fi
  : "${SAHAYAK_ACCEPTANCE_RUNNER:=$APP_DIR/scripts/railway_sandbox_task_runner.py}"
  if [ ! -f "$SAHAYAK_ACCEPTANCE_RUNNER" ]; then
    log "SAHAYAK_ACCEPTANCE_RUNNER does not exist"
    exit 2
  fi
  export SAHAYAK_ACCEPTANCE_RUNNER SAHAYAK_BRIDGE_TOKEN_FILE
fi

LOCK_FILE="$RUNTIME_DATA_DIR/sahayak.lock"
if [ -L "$LOCK_FILE" ]; then
  log "refusing a symbolic-link single-instance lock path"
  exit 2
fi
if ! python -m apps.run_lite --check-lock --lock-file "$LOCK_FILE" >&2; then
  log "live single-instance lock detected; refusing duplicate startup"
  exit 1
fi

log "starting accepted SQLite + InlineQueue + polling Lite runtime supervisor"
exec python "$APP_DIR/scripts/railway_supervisor.py"
