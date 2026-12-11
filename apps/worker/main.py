"""Worker process placeholder (Roadmap Phase 0).

This is replaced in Phase 2 with a real ``arq`` worker (``WorkerSettings``). For
now it keeps the ``worker`` compose service alive using the same image as the
API, so ``docker compose up`` is a working baseline.
"""

from __future__ import annotations

import asyncio


async def main() -> None:
    # Wait forever: an arq WorkerSettings replaces this in Phase 2.
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
