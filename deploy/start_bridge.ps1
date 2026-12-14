# start_bridge.ps1 -- safe detached launcher for the CANDIDATE tree bridge.
#
# REVIEW/DEPLOY helper: launches benchmarks\hermes\bridge_serve.py from the
# CANDIDATE tree (default C:\Users\ASUS OLED\projects\sahayak-phase02) with the
# candidate venv interpreter. This is NOT the deployed production tree
# (C:\Users\ASUS OLED\projects\sahayak); production is untouched here.
#
# Authorization (strictly read-only):
#   * Uses the EXISTING standing daily authorization ledger only:
#       benchmarks\hermes\daily_budget.json (+ sibling .auth.json).
#     Both must preexist; this launcher READS and validates them (auth_id
#     agreement, rolling window, marker-bound caps, exhaustion and request
#     count) and never writes, renews, or mints authorization material.
#   * Rolling 24h caps: 200 requests / 4M input / 200K output / $0.10.
#     Capacity returns as individual events age out; there is no fixed expiry.
#   * Fixed sprint_budget_v7/v8 ledgers remain audit evidence and are never
#     selected for normal live inference.
#   * bridge_serve.py defaults to the daily path; the launcher also passes the
#     validated absolute path via SAHAYAK_BRIDGE_LEDGER so its -Ledger argument
#     and the child cannot select different authorizations.
#
# Token handling:
#   * Reads the scoped loopback bridge token from an EXISTING token file
#     (default C:\Users\ASUS OLED\projects\hermes-dev\sprint\bridge_token_v7.txt).
#     ACL gate: the file must have no broad Allow entries (Everyone /
#     BUILTIN\Users / Authenticated Users / Guests), must have a privileged or
#     owner Allow entry (current user owning the file qualifies -- user-only
#     ACLs are accepted), and the current user must have access directly or
#     via a group entry.
#   * The token value is passed ONLY via the child process environment
#     (SAHAYAK_BRIDGE_TOKEN). It is never printed, logged, echoed, or placed
#     in argv.
#
# Provider key preflight (no secrets read):
#   * TOKEN_HARBOR_API_KEY must be available to the bridge via the launcher
#     environment (preserved through scrubbing when already present) or via
#     benchmarks\cloud\.env.bench in the candidate tree (_creds.resolve reads
#     it inside the child). This launcher only checks that the file PATH
#     exists -- it never reads, prints, or copies credential contents.
#
# Environment hygiene:
#   * Before launch, the launcher scrubs inherited app/agent variable families
#     (SAHAYAK_*, HERMES_*, provider key families, etc.) from its own
#     environment so the child starts with the system process env minus
#     ambient credentials; TOKEN_HARBOR_API_KEY is explicitly preserved.
#   * The scrub affects only this ephemeral launcher process; the operator's
#     shell environment is untouched.
#
# Operation:
#   * Refuses to start if 127.0.0.1:8791 is already listening.
#   * Launches detached via Start-Process with stdout/stderr redirected to
#     timestamped files under <BridgeRoot>\logs (no pipes left undrained).
#   * After ~4s verifies the process is alive and the loopback listener is up,
#     then reports PID and log paths only.
#   * PARSE-CHECK ONLY until the owner authorizes a run: do not execute
#     without explicit owner approval.

[CmdletBinding()]
param(
    # Candidate tree root containing .venv and benchmarks\hermes\bridge_serve.py.
    [string]$BridgeRoot = "C:\Users\ASUS OLED\projects\sahayak-phase02",
    # Existing scoped bridge token file; never created by this launcher.
    [string]$TokenFile  = "C:\Users\ASUS OLED\projects\hermes-dev\sprint\bridge_token_v7.txt",
    # Existing rolling daily authorization ledger; empty -> derived from BridgeRoot.
    [string]$Ledger     = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Fail([string]$msg) {
    [Console]::Error.WriteLine("start_bridge: $msg")
    exit 1
}

if (-not $Ledger) {
    $Ledger = Join-Path $BridgeRoot "benchmarks\hermes\daily_budget.json"
}
if (-not [IO.Path]::IsPathRooted($Ledger) -or [IO.Path]::GetExtension($Ledger) -ne '.json') {
    Fail "Ledger must be an absolute .json path."
}

# --- preflight: candidate tree artifacts ------------------------------------
$bridge = Join-Path $BridgeRoot "benchmarks\hermes\bridge_serve.py"
$py     = Join-Path $BridgeRoot ".venv\Scripts\python.exe"
foreach ($p in @($BridgeRoot, $bridge, $py)) {
    if (-not (Test-Path -LiteralPath $p)) { Fail "missing: $p" }
}

# --- token file: exist + restrictive ACL gate (no contents read here) --------
if (-not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) {
    Fail "token file not found: $TokenFile (this launcher never creates one)"
}

function Test-TokenFileAcl {
    # Restrictive-ACL gate for the CURRENT operator. Accepts user-only ACLs:
    # passes when (a) no broad Allow entries exist, (b) a privileged or owner
    # Allow entry exists (current-user ownership qualifies; SYSTEM or
    # Administrators entries also qualify), and (c) the current user has Allow
    # access directly or through one of their group entries.
    param([string]$Path)
    $acl = Get-Acl -LiteralPath $Path
    $ident = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $currentSid = $ident.User.Value
    $ownerIsUser = $false
    try {
        $ownerSid = ([System.Security.Principal.NTAccount]$acl.Owner).Translate(
            [System.Security.Principal.SecurityIdentifier]).Value
        $ownerIsUser = ($ownerSid -eq $currentSid)
    } catch { $ownerIsUser = $false }

    $groupSids = @()
    foreach ($g in $ident.Groups) { if ($g) { $groupSids += $g.Value } }

    $broadSids = @('S-1-1-0', 'S-1-5-32-545', 'S-1-5-11', 'S-1-5-32-546')

    $privileged = $ownerIsUser
    $userAccess = $false
    $broad = @()
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) { continue }
        $id = $rule.IdentityReference
        $sid = $null
        try { $sid = $id.Translate([System.Security.Principal.SecurityIdentifier]).Value } catch { $sid = $null }
        if ($sid -eq 'S-1-5-18' -or $sid -eq 'S-1-5-32-544' -or
            ($ownerIsUser -and $id.Value -eq $acl.Owner)) {
            $privileged = $true
        }
        if ($sid -eq $currentSid -or ($sid -and $groupSids -contains $sid) -or $id.Value -eq $ident.Name) {
            $userAccess = $true
        }
        if ($sid -and $broadSids -contains $sid) { $broad += $id.Value }
    }

    $result = @{ Ok = $true; Reason = ""; Warn = "" }
    if ($broad.Count -gt 0) {
        $result.Ok = $false
        $result.Reason = 'broad Allow entries present: {0} -- restrict with: icacls "{1}" /inheritance:r /grant:r "{2}:R"' -f ($broad -join ', '), $Path, $env:USERNAME
    } elseif (-not $privileged) {
        $result.Ok = $false
        $result.Reason = "no owner/SYSTEM/Administrators Allow entry (owner=$($acl.Owner))"
    } elseif (-not $userAccess) {
        $result.Ok = $false
        $result.Reason = "current user has no Allow entry on the file"
    } elseif (-not $acl.AreAccessRulesProtected) {
        $result.Warn = 'ACL inheritance enabled; entries are currently user-scoped -- consider: icacls "{0}" /inheritance:r' -f $Path
    }
    return $result
}

$aclCheck = Test-TokenFileAcl -Path $TokenFile
if (-not $aclCheck.Ok) { Fail "token file ACL too open: $($aclCheck.Reason)" }
if ($aclCheck.Warn) { Write-Host "note: $($aclCheck.Warn)" }

$token = (Get-Content -LiteralPath $TokenFile -Raw).Trim()
if (-not $token) { Fail "token file is empty." }
if ($token -match '\s') { Fail "token file must contain a single token with no embedded whitespace." }
# $token is never printed, echoed, or logged below; child environment only.

# --- provider credential preflight (path/env presence only; never read) ------
# TOKEN_HARBOR_API_KEY resolves inside the child via _creds.resolve():
# environment first, then benchmarks\cloud\.env.bench. We only verify that one
# of the two sources plausibly exists -- no contents are read or printed here.
$benchEnv = Join-Path $BridgeRoot "benchmarks\cloud\.env.bench"
if (-not $env:TOKEN_HARBOR_API_KEY -and -not (Test-Path -LiteralPath $benchEnv -PathType Leaf)) {
    Fail "TOKEN_HARBOR_API_KEY not in launcher env and no .env.bench at $benchEnv -- bridge would REFUSE."
}

# --- authorization ledger validation (read-only; both must preexist) ---------
$authPath = if ($Ledger -match '\.json$') { $Ledger -replace '\.json$', '.auth.json' } else { "$Ledger.auth.json" }
foreach ($p in @($Ledger, $authPath)) {
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
        Fail "authorization material missing: $p (must preexist; this launcher never creates or mints one)"
    }
}
$Ledger = (Resolve-Path -LiteralPath $Ledger).Path
$led  = Get-Content -LiteralPath $Ledger -Raw | ConvertFrom-Json
$auth = Get-Content -LiteralPath $authPath -Raw | ConvertFrom-Json
$ledAuthId  = [string]$led.auth_id
$authAuthId = [string]$auth.auth_id
if (-not $ledAuthId -or -not $authAuthId) { Fail "auth_id missing in ledger or .auth.json." }
if ($ledAuthId -ne $authAuthId) { Fail "auth_id mismatch between ledger and .auth.json -- refusing." }
if ([double]$led.rolling_window_seconds -ne 86400.0 -or
    [double]$auth.rolling_window_seconds -ne 86400.0) {
    Fail "daily authorization must use the same rolling 86400-second window in ledger and marker."
}
$termChecks = @(
    @{ Name = 'max_requests'; Expected = 200.0 },
    @{ Name = 'max_input_tokens'; Expected = 4000000.0 },
    @{ Name = 'max_output_tokens'; Expected = 200000.0 },
    @{ Name = 'max_cost_usd'; Expected = 0.10 }
)
foreach ($term in $termChecks) {
    $name = [string]$term.Name
    if ([double]$auth.$name -ne [double]$term.Expected) {
        Fail "activation marker $name does not match the authorized daily cap."
    }
}
if ([bool]$led.exhausted) { Fail "ledger marks the current rolling window exhausted." }
$usedReq = [int]$led.used_requests
if ($usedReq -ge 200) { Fail "rolling request budget currently exhausted (used_requests=$usedReq/200)." }
Write-Host "ledger ok: $Ledger (rolling used_requests=$usedReq/200, window=24h)"

# --- single-instance guard: loopback port 8791 -------------------------------
$busy = @(Get-NetTCPConnection -LocalPort 8791 -State Listen -ErrorAction SilentlyContinue)
if ($busy.Count -gt 0) {
    $busyPids = @($busy | ForEach-Object { $_.OwningProcess } | Sort-Object -Unique) -join ','
    Fail "port 8791 already listening (owning pid(s): $busyPids) -- refusing to start a second bridge."
}

# --- environment scrub (launcher process only; system env otherwise kept) ----
# Removes inherited app/agent variable families so the child does not inherit
# ambient credentials or stale bridge settings. TOKEN_HARBOR_API_KEY is
# deliberately NOT matched by any pattern below and is preserved when present;
# the child falls back to .env.bench when it is absent.
$scrubPatterns = @(
    'SAHAYAK_*', 'HERMES_*',
    'OPENAI_*', 'ANTHROPIC_*', 'GEMINI_*',
    'GOOGLE_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS', 'AZURE_OPENAI_*',
    'DASHSCOPE_*', 'DEEPSEEK_*', 'GROQ_*', 'MISTRAL_*', 'COHERE_*',
    'HF_*', 'HUGGING*', 'ZHIPU_*', 'MOONSHOT_*', 'QWEN_*',
    'FIREWORKS_*', 'TOGETHER_*', 'RESEND_*'
)
$removed = 0
$envNames = @(Get-ChildItem env: | ForEach-Object { $_.Name })
foreach ($name in $envNames) {
    foreach ($pat in $scrubPatterns) {
        if ($name -like $pat) {
            Remove-Item -LiteralPath "env:$name" -ErrorAction SilentlyContinue
            $removed++
            break
        }
    }
}
Write-Host "env scrub: removed $removed inherited app/agent variable(s); TOKEN_HARBOR_API_KEY preserved if present."

# --- logs directory + detached launch (file redirection, no pipes) -----------
$logDir = Join-Path $BridgeRoot "logs"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$stamp  = Get-Date -Format 'yyyyMMdd_HHmmss'
$outLog = Join-Path $logDir "bridge_stdout_$stamp.log"
$errLog = Join-Path $logDir "bridge_stderr_$stamp.log"

# SAHAYAK_BRIDGE_MAX_OUTPUT is optional; default 8192 inside bridge_serve.py.
# This bounds one response only; the marker-bound rolling daily caps still apply.
$env:SAHAYAK_BRIDGE_TOKEN = $token
$env:SAHAYAK_BRIDGE_LEDGER = $Ledger
try {
    # Token travels via environment only (set above, inherited by the child,
    # removed from this launcher right after spawn). Never in argv, never logged.
    $proc = Start-Process -FilePath $py `
        -ArgumentList '"benchmarks\hermes\bridge_serve.py"' `
        -WorkingDirectory $BridgeRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog `
        -PassThru
} finally {
    Remove-Item -LiteralPath "env:SAHAYAK_BRIDGE_TOKEN" -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath "env:SAHAYAK_BRIDGE_LEDGER" -ErrorAction SilentlyContinue
}

# --- liveness / listener check; report PID and log paths only ----------------
# The venv launcher is a shim: the listener is normally its base-Python child.
# Walk ancestry instead of requiring the listener PID to equal $proc.Id.
$listenerPid = 0
for ($attempt = 0; $attempt -lt 20 -and -not $listenerPid; $attempt++) {
    Start-Sleep -Seconds 1
    if ($proc.HasExited) {
        Fail "bridge exited immediately (code $($proc.ExitCode)). Inspect stderr log on disk (paths only, no token material): $errLog"
    }
    $processes = @(Get-CimInstance Win32_Process)
    $listeners = @(Get-NetTCPConnection -LocalPort 8791 -State Listen -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
        $current = $processes | Where-Object { $_.ProcessId -eq $listener.OwningProcess } | Select-Object -First 1
        $seen = @{}
        while ($current -and -not $seen.ContainsKey([string]$current.ProcessId)) {
            if ($current.ProcessId -eq $proc.Id) {
                $listenerPid = [int]$listener.OwningProcess
                break
            }
            $seen[[string]$current.ProcessId] = $true
            if (-not $current.ParentProcessId) { break }
            $parentId = $current.ParentProcessId
            $current = $processes | Where-Object { $_.ProcessId -eq $parentId } | Select-Object -First 1
        }
        if ($listenerPid) { break }
    }
}
if ($listenerPid) {
    Write-Host "bridge up: launcher pid=$($proc.Id), listener pid=$listenerPid on 127.0.0.1:8791"
} else {
    Write-Host "WARNING: launcher pid=$($proc.Id) alive but no descendant listener on 8791; inspect stderr log: $errLog"
}
Write-Host "stdout: $outLog"
Write-Host "stderr: $errLog"
Write-Host "bridge enforces the rolling 24h caps and stays up as old usage ages out; it does not self-renew or alter authorization terms."
exit 0
