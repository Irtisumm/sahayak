"""Regression tests for independent-review security/recovery fixes."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select

from apps import agent_tasks
from apps.agent_tasks import AgentTaskConfig
from core.db.models import Outbox

ROOT = Path(__file__).resolve().parents[1]


def _load_supervisor() -> ModuleType:
    path = ROOT / "scripts" / "railway_supervisor.py"
    spec = importlib.util.spec_from_file_location("railway_supervisor_security_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


supervisor = _load_supervisor()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "127.0.0.1", "8.8.8.8", "169.254.1.1", "not-ip"])
def test_worker_proxy_listen_host_rejects_unsafe_explicit_addresses(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("SAHAYAK_PROXY_LISTEN_HOST", host)
    with pytest.raises(RuntimeError, match="private IPv4"):
        supervisor._private_ip()


def test_worker_proxy_listen_host_accepts_private_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHAYAK_PROXY_LISTEN_HOST", "172.30.0.2")
    assert supervisor._private_ip() == "172.30.0.2"


def test_read_manifest_rejects_tampered_artifact_hash(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-tampered"
    task_dir.mkdir()
    artifact = task_dir / "report.txt"
    artifact.write_text("original", encoding="utf-8")
    manifest = task_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "ok": True,
                "summary": "done",
                "artifacts": [
                    {
                        "path": str(artifact.resolve()),
                        "size": artifact.stat().st_size,
                        "sha256": hashlib.sha256(b"different").hexdigest(),
                    }
                ],
                "spend": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sha256"):
        agent_tasks._read_manifest(manifest)


async def test_duplicate_same_minute_task_is_suppressed_by_durable_ack(
    fake_deps: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = tmp_path / "run_acceptance.py"
    runner.write_text("# fake runner\n", encoding="utf-8")
    token = tmp_path / "token.txt"
    token.write_text("synthetic-token", encoding="utf-8")
    results = tmp_path / "results"
    results.mkdir()
    config = AgentTaskConfig(
        runner=runner.resolve(),
        token_file=token,
        results_dir=results,
        timeout_seconds=10.0,
    )
    monkeypatch.setattr(
        AgentTaskConfig,
        "from_env",
        classmethod(lambda cls, settings=None: config),
    )
    monkeypatch.setattr(agent_tasks.time, "time", lambda: 1_700_000_000.0)
    calls: list[str] = []

    async def fake_run(
        _config: AgentTaskConfig, slug: str, _text: str, **_kwargs: object
    ) -> None:
        calls.append(slug)

    monkeypatch.setattr(agent_tasks, "_run_subprocess", fake_run)
    await agent_tasks.run_agent_task(fake_deps, "12345", "একই কাজ বানাও")
    await agent_tasks.run_agent_task(fake_deps, "12345", "একই কাজ বানাও")
    assert len(calls) == 1
    async with fake_deps.session_factory() as session:
        keys = (await session.execute(select(Outbox.dedupe_key))).scalars().all()
    assert keys.count(f"agent-task:{calls[0]}:ack") == 1
