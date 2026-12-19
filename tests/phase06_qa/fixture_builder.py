"""Build disposable synthetic valid/invalid release fixtures for QA self-tests."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

ROOT_FILES = {
    ".env.example",
    "pyproject.toml",
    "README.md",
    "AGENTS.md",
    "Makefile",
    "Dockerfile",
    ".dockerignore",
    ".gitignore",
    ".gitattributes",
    "alembic.ini",
}
INCLUDE_PREFIXES = (
    "apps/",
    "core/",
    "migrations/",
    "prompts/",
    "skills_repo/",
    "deploy/",
    "scripts/",
)
EXTRA_FILES = {"benchmarks/hermes/bridge_serve.py"}

SYSTEMD_UNIT = """[Unit]
Description=Sahayak LITE runtime (SQLite + InlineQueue + polling)
After=network.target

[Service]
Type=simple
User=sahayak
Group=sahayak
WorkingDirectory=/var/lib/sahayak
StateDirectory=sahayak
ReadWritePaths=/var/lib/sahayak
Environment=TELEGRAM_MODE=polling
Environment=DATABASE_URL=sqlite+aiosqlite:////var/lib/sahayak/data/sahayak.db
Environment=SAHAYAK_TASK_RESULTS_DIR=/var/lib/sahayak/data/agent-tasks
Environment=SAHAYAK_SKILLS_DIR=/var/lib/sahayak/skills_repo
Environment=SAHAYAK_LLM_BUDGET_STATE_PATH=/var/lib/sahayak/var/llm_budget_state.json
Environment=SAHAYAK_BRIDGE_LEDGER=/var/lib/sahayak/var/daily_budget.json
ExecStartPre=/opt/sahayak/deploy/cloud/scripts/recover-lock.py
ExecStart=/opt/sahayak/.venv/bin/python -m apps.run_lite
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

RECOVER_LOCK = '''#!/usr/bin/env python3
"""Recover a stale sahayak.lock left by a crashed process (PID liveness check)."""
import os
from pathlib import Path

LOCK = Path("/var/lib/sahayak/data/sahayak.lock")
if LOCK.exists():
    try:
        pid = int(LOCK.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        pid = 0
    alive = False
    if pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    if not alive:
        LOCK.unlink(missing_ok=True)
'''

BACKUP_SCRIPT = '''#!/usr/bin/env python3
"""Backup the full persistent Sahayak data root (SQLite online backup)."""
import os
import sqlite3
import tarfile
import tempfile
from pathlib import Path

DATA_ROOT = Path(os.environ.get("SAHAYAK_DATA_ROOT", "/var/lib/sahayak"))
BACKUP_DIR = Path(os.environ.get("SAHAYAK_BACKUP_DIR", "/var/backups/sahayak"))
DB_PATH = DATA_ROOT / "data" / "sahayak.db"

def backup_database():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    out = BACKUP_DIR / "sahayak.db"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(out)
    src.backup(dst)
    dst.close()
    src.close()
    check = sqlite3.connect(out)
    assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    check.close()
    return out

def backup_state():
    # Full state archive covers DB, memory/RAG, skills, artifacts, outbox, budget ledger.
    archive = BACKUP_DIR / "state.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(DATA_ROOT, arcname="sahayak-state")
    return archive

if __name__ == "__main__":
    backup_database()
    backup_state()
'''

ROLLBACK_SCRIPT = '''#!/usr/bin/env python3
"""Disposable rollback rehearsal: restore into a fresh temporary directory only."""
import os
import sqlite3
import tempfile
from pathlib import Path

BACKUP_PATH = Path(os.environ.get("SAHAYAK_RESTORE_BACKUP", "/var/backups/sahayak/sahayak.db"))

def rehearse_restore():
    with tempfile.TemporaryDirectory(prefix="sahayak-rollback-") as tmp:
        target = Path(tmp) / "restored.db"
        src = sqlite3.connect(BACKUP_PATH)
        dst = sqlite3.connect(target)
        src.backup(dst)
        dst.close()
        src.close()
        check = sqlite3.connect(target)
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        check.close()
        return target

if __name__ == "__main__":
    rehearse_restore()
'''

COMPOSE = """services:
  hermes-worker:
    image: hermes-worker:zk4417-acceptance
    user: "10001:10001"
    volumes:
      - /var/lib/sahayak/skills_repo:/opt/data/skills:ro
    networks:
      - sahayak-internal
  sahayak-bridge-proxy:
    image: sahayak-bridge-proxy:local
    networks:
      - sahayak-internal
    environment:
      TOKEN_HARBOR_API_KEY: ${TOKEN_HARBOR_API_KEY}
networks:
  sahayak-internal:
    internal: true
"""

MONITOR_SERVICE = """[Unit]
Description=Sahayak persistent-state and service health check (Ollama optional)
[Service]
Type=oneshot
User=sahayak
Group=sahayak
WorkingDirectory=/opt/sahayak/current
ExecStart=/opt/sahayak/current/.venv/bin/python /opt/sahayak/current/scripts/cloud_ops.py monitor --data-root /var/lib/sahayak/data --services sahayak-lite.service,sahayak-bridge.service,sahayak-hermes-proxies.service --minimum-free-bytes 536870912
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
SyslogIdentifier=sahayak-monitor
"""

R2_MODULE = '''"""Optional encrypted Cloudflare R2 backup adapter (disabled by default)."""
from __future__ import annotations

from typing import Any


class R2BackupClient:
    """No network is touched unless enabled is explicitly true."""

    def __init__(self, enabled: bool = False, endpoint: str = "") -> None:
        self.enabled = enabled
        self.endpoint = endpoint

    def upload(self, key: str, data: bytes) -> Any:
        if not self.enabled:
            return None
        # Deliberately lazy import: disabled deployments need no S3/HTTP client.
        import urllib.request

        request = urllib.request.Request(
            "https://" + self.endpoint + "/" + key, data=data, method="PUT"
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
'''

SCHEDULER_ENGINE = '''"""Durable SQLite/DB scheduler engine (Phase 6 fixture)."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.db.models import Schedule


class SchedulerEngine:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def create(self, schedule_id: str, goal: str, cron: str) -> None:
        async with self.session_factory() as session:
            session.add(
                Schedule(
                    id=schedule_id,
                    goal=goal,
                    cron=cron,
                    enabled=True,
                    next_run_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await session.commit()

    async def run_due_schedules(self) -> list[str]:
        now = datetime.now(UTC).replace(tzinfo=None)
        ran: list[str] = []
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(Schedule).where(
                        Schedule.enabled == True,  # noqa: E712
                        Schedule.next_run_at <= now,
                    )
                )
            ).scalars().all()
            for row in rows:
                row.last_run_at = now
                row.next_run_at = now
                ran.append(row.id)
            await session.commit()
        return ran

    async def claim_due(self) -> list[str]:
        await self.session_factory()
        return await self.run_due_schedules()
'''


def _copy_base(dest: Path, *, include_untracked: bool) -> None:
    command = ["git", "-C", str(REPO_ROOT), "ls-files"]
    if include_untracked:
        # Phase 6 is intentionally uncommitted. Include its source, never
        # ignored runtime state or credentials.
        command.extend(("--cached", "--others", "--exclude-standard"))
    sources = subprocess.check_output(command, text=True, encoding="utf-8").splitlines()
    copied = 0
    for rel in sources:
        rel_posix = rel.replace("\\", "/")
        if not (
            rel_posix in ROOT_FILES
            or rel_posix in EXTRA_FILES
            or any(rel_posix.startswith(prefix) for prefix in INCLUDE_PREFIXES)
        ):
            continue
        path = Path(rel_posix)
        if (
            "__pycache__" in path.parts
            or path.suffix.lower() in {".pyc", ".pyo", ".db", ".sqlite", ".token", ".key", ".pem"}
            or (path.name.startswith(".env") and path.name != ".env.example")
        ):
            continue
        src = REPO_ROOT / rel_posix
        if not src.is_file() or src.is_symlink():
            continue
        target = dest / rel_posix
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied += 1
    if copied == 0:
        raise RuntimeError("no base files copied for fixture")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def apply_valid_overlays(dest: Path) -> None:
    _write(dest / "deploy/cloud/systemd/sahayak-lite.service", SYSTEMD_UNIT)
    _write(dest / "deploy/cloud/scripts/recover-lock.py", RECOVER_LOCK)
    _write(dest / "deploy/cloud/scripts/backup.py", BACKUP_SCRIPT)
    _write(dest / "deploy/cloud/scripts/rollback_rehearsal.py", ROLLBACK_SCRIPT)
    _write(dest / "deploy/cloud/hermes-worker.compose.yml", COMPOSE)
    # Valid cloud release must not make local Ollama a mandatory monitor service.
    _write(dest / "deploy/cloud/operations/sahayak-monitor.service", MONITOR_SERVICE)

    plugin = dest / "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/__init__.py"
    if plugin.exists():
        text = plugin.read_text(encoding="utf-8")
        old = """    fallback_models=(
        "sahayak-qwen3-4b",
        "sahayak-gemini-flash-lite",
        "sahayak-gpt-4o-mini",
    ),"""
        text = text.replace(old, "    fallback_models=(),")
        plugin.write_text(text, encoding="utf-8")

    env_example = dest / ".env.example"
    if env_example.exists():
        text = env_example.read_text(encoding="utf-8")
        text += "\n# Optional Cloudflare R2 backup (off by default)\nR2_ENABLED=false\nR2_ACCOUNT_ID=\nR2_ACCESS_KEY_ID=\nR2_SECRET_ACCESS_KEY=\nR2_BUCKET=\n"
        env_example.write_text(text, encoding="utf-8")

    if not (dest / "core/cloud/s3_transport.py").exists():
        _write(
            dest / "core/cloud/__init__.py",
            '"""Optional cloud adapters (all disabled by default)."""\n',
        )
        _write(dest / "core/cloud/r2.py", R2_MODULE)
    if not (dest / "apps/scheduler_lite.py").exists():
        _write(dest / "core/scheduler/engine.py", SCHEDULER_ENGINE)
    run_lite = dest / "apps/run_lite.py"
    if run_lite.exists():
        text = run_lite.read_text(encoding="utf-8")
        text += "\n# Phase 6 fixture wiring marker: core.scheduler (scheduler_loop)\n"
        run_lite.write_text(text, encoding="utf-8")


def init_git(dest: Path, tag: str = "sahayak-v2-phase06-test") -> None:
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(dest.parent),
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "COMSPEC": os.environ.get("COMSPEC", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
    }
    commands = [
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.name=QA Fixture",
            "-c",
            "user.email=qa@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "synthetic QA fixture",
        ],
        ["git", "tag", tag],
    ]
    for command in commands:
        subprocess.run(command, cwd=str(dest), env=env, check=True, capture_output=True, text=True)


def build_fixture(dest: Path, *, overlays: bool = True, git: bool = True) -> Path:
    dest = Path(dest).resolve()
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    _copy_base(dest, include_untracked=overlays)
    if overlays:
        apply_valid_overlays(dest)
    if git:
        init_git(dest)
    return dest
