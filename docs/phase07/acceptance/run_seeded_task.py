"""Production driver: run a seeded follow-up task through the real task path.

Usage (inside the deployed container):
    /opt/venv/bin/python /tmp/run_seeded_task.py <source_task_id> <prompt_file> [slug_prefix] [--manual-seed DIR]

Uses the production Settings/Deps, AgentTaskConfig, Sandbox runner, bridge and
artifact outbox. Seeds come either from the source task's verified artifacts
(_stage_resume_seed) or from a manual host directory (copied into the new
task's seed workspace). It never prints prompt bodies or secret values.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app")

from apps import task_records
from apps.agent_tasks import (
    AgentTaskConfig,
    _stage_resume_seed,
    run_resumed_agent_task,
)
from core.config import Settings
from core.deps import Deps


async def main() -> int:
    if len(sys.argv) < 3:
        print(
            "usage: run_seeded_task.py <source_task_id> <prompt_file> [prefix] [--manual-seed DIR]"
        )
        return 2
    source_id = sys.argv[1]
    prompt_text = await asyncio.to_thread(Path(sys.argv[2]).read_text, encoding="utf-8")
    prefix = "task"
    manual_seed: Path | None = None
    args = sys.argv[3:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--manual-seed" and index + 1 < len(args):
            manual_seed = Path(args[index + 1])
            index += 2
            continue
        if not arg.startswith("--"):
            prefix = arg
        index += 1

    settings = Settings()
    deps = Deps(settings)
    chat_id = settings.owner_telegram_id
    config = AgentTaskConfig.from_env()
    print(
        "CONFIG "
        + json.dumps(
            {
                "enabled": config.enabled,
                "network": config.network,
                "proxy": config.research_proxy,
                "timeout": config.timeout_seconds,
                "checkpoint": os.environ.get("SAHAYAK_SANDBOX_CHECKPOINT", ""),
            }
        ),
        flush=True,
    )
    if not config.enabled or not chat_id:
        print("REFUSED: agent task configuration or owner chat unavailable", flush=True)
        return 2
    snapshot = await task_records.snapshot(deps, source_id, chat_id)
    if snapshot is None:
        print("REFUSED: source task not found", flush=True)
        return 2
    print(
        f"SOURCE {snapshot.task_id} status={snapshot.status} artifacts={len(snapshot.artifacts)}",
        flush=True,
    )
    # The follow-up's goal is its own prompt, not the source task's old goal;
    # this keeps task records and any auto-continuation aligned with the new
    # request while still reusing the source task's verified artifacts.
    import dataclasses

    snapshot = dataclasses.replace(snapshot, goal=prompt_text)
    slug = f"{prefix}-" + hashlib.sha256(f"{source_id}\0{time.time_ns()}".encode()).hexdigest()[:12]
    if manual_seed is not None:
        if not manual_seed.is_dir():
            print("REFUSED: manual seed directory missing", flush=True)
            return 2
        seed_dir = config.results_dir / slug / "seed"
        if seed_dir.exists():
            shutil.rmtree(seed_dir)
        seed_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(manual_seed, seed_dir, dirs_exist_ok=True)
        inherited: list[dict[str, object]] = []
        count = sum(1 for path in seed_dir.rglob("*") if path.is_file())
        print(f"SEED(manual) {seed_dir} files={count}", flush=True)
    else:
        seed_dir, inherited, _checkpoint = await asyncio.to_thread(
            _stage_resume_seed, config.results_dir, slug, snapshot
        )
        print(
            "SEED(snapshot) "
            + str(seed_dir)
            + " "
            + json.dumps([a.get("path") for a in inherited]),
            flush=True,
        )
    await run_resumed_agent_task(
        deps,
        chat_id,
        snapshot,
        new_slug=slug,
        seed_dir=seed_dir,
        prompt=prompt_text,
        inherited_artifacts=inherited,
    )
    print(f"RETURNED {slug}", flush=True)
    # Keep this process alive until any background work it scheduled (the
    # one-shot auto-continuation after a context-exhausted partial run) drains.
    from apps import agent_tasks as _agent_tasks

    waited = 0
    while _agent_tasks._BACKGROUND_TASKS:
        pending = list(_agent_tasks._BACKGROUND_TASKS)
        waited += 1
        print(f"DRAIN {waited} pending={len(pending)}", flush=True)
        await asyncio.gather(*pending, return_exceptions=True)
    print(f"FINISHED {slug} drained={waited}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
