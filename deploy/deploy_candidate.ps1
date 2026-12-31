# deploy_candidate.ps1 — REVIEW-ONLY. Do NOT execute without explicit owner approval.
#
# Deploys the validated candidate worktree into production only after explicit owner approval.
#   - docs\ROLLBACK_RUNBOOK.md        (authoritative backup/rollback procedure)
#   - docs\DEPLOYMENT_CHECKLIST.md    (deployment steps 1-7 + Telegram acceptance)
#
# Design rules enforced here:
#   - Backup manifest must exist and be fresh before anything stops.
#   - The production .env, docker-compose.yml, data\ and backups\ are PRESERVED.
#   - Code sync uses robocopy with an EXPLICIT DIRECTORY LIST (no /MIR, no /PURGE;
#     production files outside the list are never touched or deleted).
#   - Stop is graceful first (taskkill without /F); kill -9 (taskkill /F) only as
#     a last resort after an orphan check on the lock PID.
#   - No secrets in this file: the scoped bridge token is read from its file
#     directly into the dedicated bot child environment; never printed or put
#     in argv. The existing candidate bridge and its ONE rolling daily ledger are reused.
#
# Usage (after owner approval):
#   powershell -ExecutionPolicy Bypass -File deploy\deploy_candidate.ps1 [-ApplyMigrations]
# Without -ApplyMigrations the script stops after sync + start (SQLite drift
# migration runs inside run_lite at startup; alembic 0004-0013 applies to PG
# only when explicitly requested).

[CmdletBinding()]
param(
    # Apply alembic migrations 0004->0013 to PostgreSQL (checklist step 5).
    # Default off: the live runtime is the SQLite LITE runtime; PG migration is
    # a separate owner decision (rehearsed per ROLLBACK_RUNBOOK.md §2).
    [switch]$ApplyMigrations,

    # Candidate tree (default: this repo's parent checkout)
    [string]$CandidateRoot = "C:\Users\ASUS OLED\projects\sahayak-phase06",
    # Production tree
    [string]$ProdRoot      = "C:\Users\ASUS OLED\projects\sahayak",
    # New live log (checklist step 6: the owner's preferred name is allowed)
    [string]$NewLogName    = "run_lite_live_v8.log"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$CandidateRoot    = (Resolve-Path $CandidateRoot).Path
$ProdRoot         = (Resolve-Path $ProdRoot).Path
$ProdRootPrefix   = $ProdRoot.TrimEnd('\') + '\'
$LockFile         = Join-Path $ProdRoot "data\sahayak.lock"
$Manifest         = Join-Path $ProdRoot "backups\manifest.json"
$ProdPython       = Join-Path $ProdRoot ".venv\Scripts\python.exe"
$AcceptanceRunner = "C:\Users\ASUS OLED\projects\hermes-dev\acceptance\run_acceptance.py"
$BridgeTokenFile  = "C:\Users\ASUS OLED\projects\hermes-dev\sprint\bridge_token_v7.txt"
$CandidateLedger  = "C:\Users\ASUS OLED\projects\sahayak-phase06\benchmarks\hermes\daily_budget.json"
$TaskResultsDir   = Join-Path $ProdRoot "data\agent-tasks"

# Explicit sync scope: no benchmarks, credentials, ledgers, .env, compose,
# data, backups, /MIR or /PURGE. Every required source must exist before stop.
$syncDirs = @("apps", "core", "migrations", "prompts", "skills_repo", "tests", "dashboard", "deploy/hermes-phase05")
$syncFiles = @(
    "pyproject.toml", "uv.lock", "alembic.ini", "Makefile", "README.md",
    "Dockerfile", ".env.example"
)
$requiredSourceFiles = @($syncFiles + @(
    "apps\agent_tasks.py", "apps\deliver_artifact.py",
    "core\models\provider_registry.py", "core\models\provider_repository.py",
    "core\models\provider_runtime.py", "core\model_bridge.py", "core\hermes_adapter.py",
    "apps\hermes_integration.py",
    "deploy\cloud\hermes\bridge-proxy\bridge_proxy.py",
    "deploy\hermes-phase05\plugins\model-providers\sahayak-bridge\__init__.py",
    "deploy\hermes-phase05\plugins\model-providers\sahayak-bridge\plugin.yaml"
))

function Fail($msg) {
    Write-Host "DEPLOY-ABORT: $msg" -ForegroundColor Red
    Write-Host "Rollback pointer: see docs\ROLLBACK_RUNBOOK.md (restore-back is manual, owner-instructed only; §3/§4)."
    exit 1
}

function Assert-ProdStructure {
    foreach ($p in @(
        (Join-Path $ProdRoot "apps\run_lite.py"),
        (Join-Path $ProdRoot ".env"),
        (Join-Path $ProdRoot "data\sahayak.db"),
        (Join-Path $ProdRoot "docker-compose.yml"),
        $ProdPython
    )) {
        if (-not (Test-Path $p -PathType Leaf)) { Fail "production structure unexpected, missing: $p" }
    }
}

function Test-ProdPath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        return $full.StartsWith($ProdRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}

function Test-BotShim($Process) {
    # Inspect command lines without ever printing them: they may contain secrets.
    $cmd = ([string]$Process.CommandLine).Replace('/', '\')
    $isRunLite = (
        $cmd -match '(?:^|[\s\\"])apps\\run_lite\.py(?:\s|"|$)' -or
        $cmd -match '(?:^|\s)-m\s+"?apps\.run_lite"?(?:\s|$)'
    )
    if (-not $isRunLite) { return $false }
    $cmdRooted = $cmd.IndexOf($ProdRootPrefix, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
    return (Test-ProdPath ([string]$Process.ExecutablePath)) -or $cmdRooted
}

function Get-BotProcessTree {
    $allPython = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'")
    $shims = @($allPython | Where-Object { Test-BotShim $_ })
    $shimIds = @($shims | ForEach-Object { [int]$_.ProcessId })
    # Children are python.exe processes whose PARENT is a detected shim. Never
    # invert this relation and accidentally classify the shims' own parents.
    $children = @($allPython | Where-Object { $shimIds -contains ([int]$_.ParentProcessId) })
    $tree = @($shims + $children)
    $treeIds = @($tree | ForEach-Object { [int]$_.ProcessId })
    do {
        $descendants = @($allPython | Where-Object {
            ($treeIds -notcontains ([int]$_.ProcessId)) -and
            ($treeIds -contains ([int]$_.ParentProcessId))
        })
        if ($descendants.Count -gt 0) {
            $tree += $descendants
            $treeIds += @($descendants | ForEach-Object { [int]$_.ProcessId })
        }
    } while ($descendants.Count -gt 0)
    [pscustomobject]@{ Shims = $shims; Children = $children; Tree = $tree }
}

# ---------------------------------------------------------------------------
# Step 0 — pre-flight (ALL gates pass before anything stops)
# ---------------------------------------------------------------------------
Write-Host "== Step 0: pre-flight =="
if ([string]::IsNullOrWhiteSpace($NewLogName) -or [System.IO.Path]::GetFileName($NewLogName) -ne $NewLogName) {
    Fail "NewLogName must be a file name only, so logs and rotations stay under ProdRoot"
}
Assert-ProdStructure
foreach ($d in $syncDirs) {
    $src = Join-Path $CandidateRoot $d
    if (-not (Test-Path $src -PathType Container)) { Fail "required candidate dir missing: $src" }
}
foreach ($f in $requiredSourceFiles) {
    $src = Join-Path $CandidateRoot $f
    if (-not (Test-Path $src -PathType Leaf)) { Fail "required candidate file missing: $src" }
}
foreach ($p in @($AcceptanceRunner, $BridgeTokenFile)) {
    if (-not (Test-Path $p -PathType Leaf)) { Fail "required launch file missing: $p" }
}
if ((Get-Item $BridgeTokenFile).Length -le 0) { Fail "bridge token file is empty" }
$candidatePython = Join-Path $CandidateRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $candidatePython -PathType Leaf)) { Fail "candidate Python missing: $candidatePython" }

# Retain the complete candidate test suite as a deployment safety gate.
Push-Location $CandidateRoot
try {
    & $candidatePython -m pytest -q
    if ($LASTEXITCODE -ne 0) { Fail "candidate test suite not green; aborting" }
} finally { Pop-Location }

foreach ($c in @("sahayak-postgres-1", "sahayak-redis-1")) {
    $st = docker ps --filter "name=^/$c$" --format "{{.Status}}"
    if (-not $st) { Fail "container $c is not running" }
    Write-Host "  container $c : $st"
}

# Revalidate backup freshness and hashes after the test gate, immediately
# before any production process can be stopped.
if (-not (Test-Path $Manifest -PathType Leaf)) {
    Fail "backup manifest missing: $Manifest. Run ROLLBACK_RUNBOOK.md §1 first."
}
$manifestJson = Get-Content $Manifest -Raw | ConvertFrom-Json
$manifestAgeH = ((Get-Date) - ([datetime]::Parse($manifestJson.created_utc, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AssumeUniversal -bor [System.Globalization.DateTimeStyles]::AdjustToUniversal))).TotalHours
if ($manifestAgeH -lt -0.25 -or $manifestAgeH -gt 24) {
    Fail "backup manifest timestamp is invalid or stale ($([math]::Round($manifestAgeH,1))h). Take a fresh backup per ROLLBACK_RUNBOOK.md §1."
}
foreach ($f in @("pre-deploy.dump", "pre-deploy.db")) {
    $p = Join-Path $ProdRoot "backups\$f"
    if (-not (Test-Path $p -PathType Leaf) -or ((Get-Item $p).Length -le 0)) {
        Fail "backup file missing or empty: $p"
    }
}
$dumpSha = (Get-FileHash (Join-Path $ProdRoot "backups\pre-deploy.dump") -Algorithm SHA256).Hash.ToLowerInvariant()
$dbSha   = (Get-FileHash (Join-Path $ProdRoot "backups\pre-deploy.db") -Algorithm SHA256).Hash.ToLowerInvariant()
if ($dumpSha -ne ([string]$manifestJson.postgres.sha256).ToLowerInvariant()) { Fail "pre-deploy.dump sha256 mismatch vs manifest" }
if ($dbSha -ne ([string]$manifestJson.sqlite.sha256).ToLowerInvariant()) { Fail "pre-deploy.db sha256 mismatch vs manifest" }
Write-Host "  backups fresh and sha256-verified."

# Read-only production SQLite integrity check; never rebuild or migrate here.
$sqliteCheck = "import sqlite3, sys; c=sqlite3.connect('file:data/sahayak.db?mode=ro', uri=True); rows=c.execute('PRAGMA integrity_check').fetchall(); c.close(); sys.exit(0 if rows == [('ok',)] else 1)"
Push-Location $ProdRoot
try {
    & $ProdPython -c $sqliteCheck
    if ($LASTEXITCODE -ne 0) { Fail "production SQLite integrity_check failed" }
} finally { Pop-Location }
Write-Host "  production SQLite integrity ok."

# Validate the ONE existing candidate ledger in place. This script never copies,
# creates or initializes a ledger and never starts a replacement bridge.
if (-not (Test-Path $CandidateLedger -PathType Leaf)) { Fail "active candidate ledger missing: $CandidateLedger" }
try {
    $ledgerJson = Get-Content $CandidateLedger -Raw | ConvertFrom-Json
    $ledgerRolling = [double]$ledgerJson.rolling_window_seconds
    $ledgerFlagged = [bool]$ledgerJson.exhausted
    $ledgerLimits = @(
        @{ Name = "requests"; Used = [double]$ledgerJson.used_requests; Cap = 200.0 }
        @{ Name = "input tokens"; Used = [double]$ledgerJson.used_input; Cap = 4000000.0 }
        @{ Name = "output tokens"; Used = [double]$ledgerJson.used_output; Cap = 200000.0 }
        @{ Name = "cost"; Used = [double]$ledgerJson.used_cost; Cap = 0.10 }
    )
} catch { Fail "active candidate ledger is unreadable or invalid: $CandidateLedger" }
if ($ledgerRolling -ne 86400.0) { Fail "active candidate ledger is not the rolling 24h authorization" }
if ($ledgerFlagged) { Fail "active candidate ledger is marked exhausted" }
foreach ($limit in $ledgerLimits) {
    if ($limit.Used -lt 0 -or $limit.Used -ge $limit.Cap) { Fail "candidate ledger exhausted or invalid at $($limit.Name) cap" }
}
Write-Host "  candidate ledger active and within all budget caps."

$bridgeListeners = @(Get-NetTCPConnection -LocalPort 8791 -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalAddress -eq "127.0.0.1" })
if ($bridgeListeners.Count -eq 0) { Fail "existing candidate bridge is not listening on 127.0.0.1:8791" }
Write-Host "  existing candidate bridge listener verified on 127.0.0.1:8791."

# ---------------------------------------------------------------------------
# Step 1 — identify the live bot (checklist step 3: verify PID/lock first)
# ---------------------------------------------------------------------------
Write-Host "== Step 1: identify live bot =="
$lockPid = 0
if (Test-Path $LockFile) {
    try { $lockPid = [int](Get-Content $LockFile -Raw).Trim() } catch { $lockPid = 0 }
}
if ($lockPid -le 0) { Fail "production lock missing or invalid; cannot verify the live bot lock holder" }
$botTree = Get-BotProcessTree
if ($botTree.Shims.Count -eq 0) { Fail "no production-rooted run_lite process found — verify manually." }
$shimIds = @($botTree.Shims | ForEach-Object { [int]$_.ProcessId })
$childIds = @($botTree.Children | ForEach-Object { [int]$_.ProcessId })
$treeIds = @($botTree.Tree | ForEach-Object { [int]$_.ProcessId })
$botTree.Tree | ForEach-Object { Write-Host ("  bot python pid={0} parent={1}" -f $_.ProcessId, $_.ParentProcessId) }
if ($treeIds -notcontains $lockPid) {
    Fail "lock PID $lockPid is not in the detected production bot tree; investigate before stopping (orphan/stale lock)."
}
Write-Host "  lock PID: $lockPid; direct child IDs: $($childIds -join ',')"

# ---------------------------------------------------------------------------
# Step 2 — stop the bot cleanly (graceful first, /F only as last resort)
# ---------------------------------------------------------------------------
Write-Host "== Step 2: stop bot (graceful) =="
# taskkill without /F posts WM_CLOSE to the shim's console; the child inherits
# the console, so Ctrl-C-equivalent handling unwinds asyncio.run -> the
# `finally` in apps/run_lite.py releases data\sahayak.lock (verified below).
# /T also signals the child tree.
foreach ($id in $shimIds) {
    # cmd absorbs taskkill's expected graceful-stop errors; Windows PowerShell
    # 5.1 otherwise turns its stderr into a terminating NativeCommandError.
    & $env:ComSpec /D /S /C "taskkill /PID $id /T >nul 2>nul" | Out-Null
}
Start-Sleep -Seconds 8

# Check the original descendants too: a shim may exit while its child lingers
# with a command line that no longer matches run_lite. Re-detect fresh trees as
# well, without inspecting or printing any parent process command line.
$stillAlive = @($treeIds | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
$leftTree = Get-BotProcessTree
$leftIds = @($leftTree.Tree | ForEach-Object { [int]$_.ProcessId })
$stopIds = @(($stillAlive + $leftIds) | Select-Object -Unique)

if ($stopIds.Count -gt 0) {
    Write-Host "  graceful stop incomplete; remaining python IDs: $($stopIds -join ',')"
    $lockOwnerAlive = $false
    if ($lockPid -gt 0 -and (Get-Process -Id $lockPid -ErrorAction SilentlyContinue)) { $lockOwnerAlive = $true }
    if (-not $lockOwnerAlive -and (Test-Path $LockFile)) {
        Write-Host "  lock owner is dead; lock file is stale (will be removed after confirmed exit)."
    }
    if ($lockOwnerAlive) {
        Write-Host "  WARNING: lock owner PID $lockPid still alive — force-kill will orphan the lock file; it will be cleaned after confirmed death."
    }
    Write-Host "  last resort: force-terminating remaining bot processes (kill -9 equivalent)."
    foreach ($id in $stopIds) {
        & $env:ComSpec /D /S /C "taskkill /F /T /PID $id >nul 2>nul" | Out-Null
        if ($LASTEXITCODE -ne 0 -and (Get-Process -Id $id -ErrorAction SilentlyContinue)) {
            Fail "taskkill /F failed for PID $id — manual intervention required."
        }
    }
    Start-Sleep -Seconds 3
    $leftAfterForce = @($stopIds | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
    $newLeftTree = Get-BotProcessTree
    $newLeftIds = @($newLeftTree.Tree | ForEach-Object { [int]$_.ProcessId })
    $remainingAfterForce = @(($leftAfterForce + $newLeftIds) | Select-Object -Unique)
    if ($remainingAfterForce.Count -gt 0) { Fail "bot processes still alive after force-kill: $($remainingAfterForce -join ',')" }
}

# Verify lock released; remove ONLY if the recorded PID is confirmed dead.
if (Test-Path $LockFile) {
    $lp = 0
    try { $lp = [int](Get-Content $LockFile -Raw).Trim() } catch { }
    if ($lp -gt 0 -and (Get-Process -Id $lp -ErrorAction SilentlyContinue)) {
        Fail "lock PID $lp still alive after stop; NOT removing lock — investigate."
    }
    Remove-Item $LockFile -Force
    Write-Host "  stale lock removed (owner PID $lp confirmed dead)."
}
Write-Host "  bot stopped."

# ---------------------------------------------------------------------------
# Step 3 — sync candidate -> production (EXPLICIT FILE LIST, no /MIR)
# ---------------------------------------------------------------------------
Write-Host "== Step 3: sync candidate code =="
# Preserved by omission (never touched): .env, docker-compose.yml, data\, backups\
# Robocopy directory list = tracked source/config trees known to differ between
# production @0f6a2c6 and candidate @rc2. /E copies the tree; without /MIR or
# /PURGE nothing in production is deleted, only added/overwritten from the
# candidate. NOTE: robocopy /E on these roots DOES overwrite same-named files,
# which is the intended code sync; anything not listed stays as-is.
$rcArgs = @("/E", "/COPY:DAT", "/DCOPY:DAT", "/R:2", "/W:2", "/NFL", "/NDL", "/NP")
foreach ($d in $syncDirs) {
    $src = Join-Path $CandidateRoot $d
    $dst = Join-Path $ProdRoot $d
    if (-not (Test-Path $src)) { Fail "candidate dir missing: $src" }
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    & robocopy $src $dst @rcArgs
    # robocopy exit codes 0-7 are success (bitfield); >=8 is failure.
    if ($LASTEXITCODE -ge 8) { Fail "robocopy failed for $d (exit $LASTEXITCODE)" }
}
foreach ($f in $syncFiles) {
    $src = Join-Path $CandidateRoot $f
    if (-not (Test-Path $src -PathType Leaf)) { Fail "required candidate file missing at sync: $src" }
    Copy-Item $src (Join-Path $ProdRoot $f) -Force
}
# No benchmarks\hermes, _creds, token or ledger files are copied: the existing
# candidate bridge at 127.0.0.1:8791 and candidate v8 ledger are reused in place.
Write-Host "  code synced (explicit list; production .env/docker-compose.yml/data/backups untouched)."

# ---------------------------------------------------------------------------
# Step 3.5 — re-sync the production virtualenv against the new uv.lock
# ---------------------------------------------------------------------------
Write-Host "== Step 3.5: uv sync (production .venv) =="
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) { Fail "uv not found on PATH — cannot sync .venv against the candidate uv.lock" }
Push-Location $ProdRoot
try {
    & uv sync --frozen
    if ($LASTEXITCODE -ne 0) { Fail "uv sync --frozen failed (production .venv may now mismatch uv.lock — run 'uv sync --frozen' manually to recover)" }
} finally { Pop-Location }

# ---------------------------------------------------------------------------
# Step 4 — (optional, owner-gated) apply migrations to PostgreSQL
# ---------------------------------------------------------------------------
if ($ApplyMigrations) {
    Write-Host "== Step 4: alembic upgrade head (PostgreSQL) =="
        Write-Host "  Rehearsal per ROLLBACK_RUNBOOK.md §2: 0003 -> 0013. DATABASE_URL for the"
    Write-Host "  migration must point at the PG instance (127.0.0.1:5432) via env var —"
    Write-Host "  the script does NOT read or print .env values."
    Push-Location $ProdRoot
    try {
        $env:DATABASE_URL = $env:SAHAYAK_MIGRATION_DATABASE_URL  # set by operator, never printed
        if (-not $env:DATABASE_URL) { Fail "SAHAYAK_MIGRATION_DATABASE_URL not set in environment" }
        & .\.venv\Scripts\python.exe -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) {
            Write-Host "  migration FAILED. Rollback: ROLLBACK_RUNBOOK.md §3 (clean-target restore, manual)."
            Fail "alembic upgrade head failed"
        }
    } finally {
        Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
        Pop-Location
    }
} else {
    Write-Host "== Step 4: migrations SKIPPED (-ApplyMigrations not set) =="
}

# ---------------------------------------------------------------------------
# Step 5 — start the runtime on candidate code (checklist step 6)
# ---------------------------------------------------------------------------
Write-Host "== Step 5: start runtime =="
$newLog = Join-Path $ProdRoot $NewLogName
$stderrLog = Join-Path $ProdRoot "run_lite_stderr_v8.log"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
foreach ($log in @($newLog, $stderrLog)) {
    if (Test-Path $log -PathType Leaf) {
        $rotatedName = "{0}.pre-deploy-{1}" -f ([System.IO.Path]::GetFileName($log)), $stamp
        Move-Item -LiteralPath $log -Destination (Join-Path $ProdRoot $rotatedName)
    }
}

# Build a clean child environment: retain operating-system launch variables,
# remove every inherited application secret/setting, then add only the scoped
# integration contract. All other application settings come from production .env.
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = Join-Path $env:SystemRoot "System32\cmd.exe"
# cmd supplies persistent stdout/stderr files while PowerShell 5.1 controls the
# child environment. No secret appears in this command line.
$psi.Arguments = '/D /S /C ""{0}" -m apps.run_lite 1>>"{1}" 2>>"{2}""' -f $ProdPython, $newLog, $stderrLog
$psi.WorkingDirectory = $ProdRoot
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$systemEnvNames = @(
    "ALLUSERSPROFILE", "APPDATA", "COMSPEC", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "OS", "PATH", "PATHEXT", "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "PUBLIC", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERDOMAIN",
    "USERNAME", "USERPROFILE", "WINDIR"
)
foreach ($name in @($psi.EnvironmentVariables.Keys)) {
    if ($systemEnvNames -notcontains ([string]$name)) { $psi.EnvironmentVariables.Remove($name) }
}
$psi.EnvironmentVariables["SAHAYAK_ACCEPTANCE_RUNNER"] = $AcceptanceRunner
$psi.EnvironmentVariables["SAHAYAK_BRIDGE_TOKEN_FILE"] = $BridgeTokenFile
$psi.EnvironmentVariables["SAHAYAK_TASK_RESULTS_DIR"] = $TaskResultsDir
$psi.EnvironmentVariables["SAHAYAK_TASK_LEDGER"] = $CandidateLedger
$psi.EnvironmentVariables["SAHAYAK_BRIDGE_URL"] = "http://127.0.0.1:8791/v1"
$psi.EnvironmentVariables["SAHAYAK_BRIDGE_MODEL"] = "sahayak-qwen37-flash"

# The token is never assigned to this PowerShell process's environment, logged,
# printed or passed as an argument. It exists only in the dedicated bot tree.
$bridgeToken = (Get-Content -LiteralPath $BridgeTokenFile -Raw).Trim()
if ([string]::IsNullOrWhiteSpace($bridgeToken)) { Fail "bridge token file contains no token" }
try {
    $psi.EnvironmentVariables["SAHAYAK_BRIDGE_TOKEN"] = $bridgeToken
    $proc = [System.Diagnostics.Process]::Start($psi)
    if ($null -eq $proc) { Fail "failed to start bot process" }
} finally {
    $psi.EnvironmentVariables.Remove("SAHAYAK_BRIDGE_TOKEN")
    $bridgeToken = $null
}
Write-Host "  started; log: $newLog; stderr: $stderrLog"

# ---------------------------------------------------------------------------
# Step 6 — health verification (checklist step 6)
# ---------------------------------------------------------------------------
Write-Host "== Step 6: health verification =="
Start-Sleep -Seconds 10
$lockOk = $false
$newPid = 0
if (Test-Path $LockFile) {
    try { $newPid = [int](Get-Content $LockFile -Raw).Trim() } catch { }
    if ($newPid -gt 0 -and (Get-Process -Id $newPid -ErrorAction SilentlyContinue)) { $lockOk = $true }
}
if (-not $lockOk) { Fail "lock file missing or PID not alive after start" }

$logTail = @(Get-Content $newLog -Tail 30 -ErrorAction SilentlyContinue)
# Do not echo startup logs: application output can contain sensitive values.
if (-not (($logTail -join "`n") -match "lite\.started")) { Fail "lite.started not found in new log" }
if (($logTail -join "`n") -match "lite\.already_running|lock_exists") { Fail "second-instance lock conflict in new log" }
if (($logTail -join "`n") -cmatch "Traceback|ERROR") { Fail "errors in startup log" }

# auth.rejected audit wiring: the non-owner message check is part of the
# Telegram acceptance (checklist item 5). Here we only verify the audit table
# is reachable (structure check, read-only).
Push-Location $ProdRoot
try {
    & $ProdPython -c "import sqlite3; c=sqlite3.connect('file:data/sahayak.db?mode=ro', uri=True); print('audit_logs ok:', c.execute('SELECT COUNT(*) FROM audit_logs').fetchone()[0]); c.close()"
    if ($LASTEXITCODE -ne 0) { Fail "audit_logs table not readable — auth.rejected audit path broken" }
} finally { Pop-Location }

Write-Host ""
Write-Host "DEPLOY-CANDIDATE COMPLETE (runtime up on candidate code)."
Write-Host "Next: Telegram live acceptance checklist (docs\DEPLOYMENT_CHECKLIST.md) — owner-executed."
Write-Host "ON ANY FAILURE: rollback per docs\ROLLBACK_RUNBOOK.md — restore-back is MANUAL and owner-instructed only (§3), verification per §4."
Write-Host "Smoke rule: no cloud inference until Telegram acceptance passes (checklist step 7). Existing candidate bridge/v8 ledger reused; no bridge or ledger was deployed."
