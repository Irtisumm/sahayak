"""Production acceptance driver: run one owner request through the real path.

Executed inside the deployed container so it uses the same Settings, Deps,
AgentTaskConfig, Sandbox runner, bridge authorization and artifact outbox as a
Telegram message would. It never prints the prompt body or any secret; the
prompt is read from a UTF-8 file outside the results tree.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, "/app")

from apps.agent_tasks import AgentTaskConfig, run_agent_task  # noqa: E402
from core.config import Settings  # noqa: E402
from core.deps import Deps  # noqa: E402

PROMPT_PATH = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/acc_research_prompt.txt")


async def main() -> int:
    config = AgentTaskConfig.from_env()
    status = {
        "config_enabled": config.enabled,
        "network": config.network,
        "timeout_seconds": config.timeout_seconds,
        "has_runner": config.runner is not None,
    }
    print("CONFIG " + json.dumps(status), flush=True)
    if not config.enabled:
        print("REFUSED: agent task configuration is unavailable", flush=True)
        return 2
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    print(f"PROMPT chars={len(prompt)}", flush=True)
    settings = Settings()
    deps = Deps(settings)
    chat_id = settings.owner_telegram_id
    if not chat_id:
        print("REFUSED: no owner chat id configured", flush=True)
        return 2
    await run_agent_task(deps, chat_id, prompt)
    print("TASK RETURNED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
