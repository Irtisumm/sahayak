# Phase 01B — Deployment & Rollback Plan (Non-Destructive)

Phase 01B কোড (short transactions, durable event claims, memory boundaries,
calculator hardening) এই নথির নিয়ম মেনে deploy করতে হবে। Owner approval
ছাড়া কোনো ধাপ চালানো যাবে না।

## 0. আগে যা জানা দরকার

- বট: LITE MODE, এক প্রসেস (`python -m apps.run_lite`), SQLite `data/sahayak.db` (WAL)
- বর্তমান কোড: HEAD `17902d2` + uncommitted Phase 01B changes (commit করা হয়নি)
- ব্যাকআপ (আগেই আছে): `data/backup-phase01-final-20261213-142534.db` (integrity ok)
- Docker/Postgres এই deploy-এ লাগবে না; PostgreSQL migration চালানো যাবে না

## 1. Code snapshot (deploy-এর আগে — non-destructive)

PowerShell:

```powershell
cd "C:\Users\ASUS OLED\projects\sahayak"
$ts = Get-Date -Format "yyyyMMdd-HHmmss"
$snap = "$env:TEMP\sahayak-phase01b-snap-$ts"
New-Item -ItemType Directory -Force $snap | Out-Null
git diff HEAD > "$snap\tracked-changes.patch"
git ls-files --others --exclude-standard | Out-File "$snap\untracked-list.txt" -Encoding utf8
git ls-files --others --exclude-standard | ForEach-Object {
  $dst = Join-Path $snap $_
  New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null
  Copy-Item $_ $dst
}
Get-ChildItem $snap -Recurse -File | Measure-Object | % Count
```

এতে tracked diff (docker-compose.yml সহ) + সব untracked নতুন ফাইল
(policy.py, 0006/0007 migrations, টেস্ট) এক জায়গায় থাকবে।

## 2. Database backup (SQLite backup API — WAL-safe)

```powershell
.\.venv\Scripts\python.exe -c "import sqlite3; s=sqlite3.connect(r'data\sahayak.db'); d=sqlite3.connect(r'data\backup-before-01b-live.db'); s.backup(d); d.close(); s.close(); c=sqlite3.connect(r'data\backup-before-01b-live.db'); print(c.execute('PRAGMA integrity_check').fetchone()[0]); print('prefs:', c.execute('SELECT count(*) FROM user_prefs').fetchone()[0]); print('messages:', c.execute('SELECT count(*) FROM messages').fetchone()[0])"
```

`integrity_check` = "ok" না হলে বট চালু করবেন না — backup আবার নিন।

## 3. Stop → Deploy → Start

```powershell
# চলমান PID খুঁজুন (data\sahayak.lock এর সাথে মিলিয়ে দেখুন)
$bot = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
       Where-Object { $_.CommandLine -like '*apps.run_lite*' }
$bot | Select-Object ProcessId, CommandLine

# বন্ধ করুন (শুধু Sahayak প্রসেস — অন্য python নয়)
$bot | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep 3

# PID মারা গেছে কিনা যাচাই করে তবেই stale lock সরান (blind delete নয়)
if (-not (Get-Process -Id (Get-Content .\data\sahayak.lock) -ErrorAction SilentlyContinue)) {
  Remove-Item .\data\sahayak.lock -Force
}

# চালু
.\.venv\Scripts\python.exe -m apps.run_lite
```

আলাদা উইন্ডোতে লগ: `Get-Content .\data\run_lite_live.log -Wait -Tail 20`

## 4. Startup যাচাই

লগে দেখুন: `lite.lock_acquired` → `lite.schema_migrate` (থাকলে) →
`lite.started` → কোনো `error`/`locked` লাইন নেই। Schema drift
(user_prefs.forgotten_before_at, events.claim_token/claimed_at) প্রথম
স্টার্টে auto-ALTER হবে।

## 5. Non-destructive rollback

> **SUPERSEDED (2026-12-15):** this section's in-place restore over
> `data/sahayak.db` is superseded by the authoritative
> [ROLLBACK_RUNBOOK.md](ROLLBACK_RUNBOOK.md) §1–§5 (backup → clean disposable
> restore → verify → owner authorization). Kept for history only; do not
> execute this legacy procedure.

```powershell
# নতুন বট বন্ধ
$bot = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
       Where-Object { $_.CommandLine -like '*apps.run_lite*' }
$bot | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep 3

# DB ফেরত (deploy-আগের backup → বর্তমান ফাইলের জায়গায়; wal/shm-ও সরান)
Copy-Item .\data\backup-before-01b-live.db .\data\sahayak.db -Force
Remove-Item .\data\sahayak.db-wal, .\data\sahayak.db-shm -ErrorAction SilentlyContinue

# কোড ফেরত — non-destructive stash (untracked সহ; পরে pop করে Phase 01B ফেরত পাবেন)
git stash push --include-untracked -m "phase01b-wip"
git stash show -p | Out-Null   # শুধু যাচাই

# পুরোনো কোডে চালু
.\.venv\Scripts\python.exe -m apps.run_lite
```

Phase 01B আবার দরকার হলে: `git stash pop` → lock পরিষ্কার → চালু।
`docker-compose.yml`-এর পরিবর্তনও stash-এ যাবে — পরে `git checkout stash@{0} -- docker-compose.yml`
দিয়ে আলাদাভাবে ফেরানো যায়।

## 6. সীমাবদ্ধতা

- Crash-এর পরে reply **at-least-once** হতে পারে (Telegram idempotency-key নেই)।
- Historical raw messages-এ পুরোনো fact থাকতে পারে — retrieval filter করে,
  কিন্তু সেটা **physical erasure নয়** (backup ও raw transcript থেকে যায়)।
