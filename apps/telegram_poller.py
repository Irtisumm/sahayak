"""Telegram polling intake (default) — PROJECT_PLAN.md Step 2 B3."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

from core.db.settings import get_setting, set_setting
from core.security.constitution import verify_constitution

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.telegram_poller")


async def load_offset(deps: Deps) -> int:
    async with deps.session_factory() as session:
        stored = await get_setting(session, "telegram.offset")
        return stored if isinstance(stored, int) and stored > 0 else 0


async def save_offset(deps: Deps, offset: int) -> None:
    async with deps.session_factory() as session:
        await set_setting(session, "telegram.offset", offset)
        await session.commit()


async def run_poller(deps: Deps, *, once: bool = False) -> None:
    adapter = deps.telegram
    await adapter.delete_webhook()

    offset = await load_offset(deps)
    backoff = 1.0
    while True:
        try:
            updates = await adapter.get_updates(offset, long_poll_timeout=30)
            max_id = 0
            for update in updates:
                await deps.gateway.ingest("telegram", update)
                update_id = int(update.get("update_id") or 0)
                max_id = max(max_id, update_id)
            if max_id:
                offset = max_id + 1
                await save_offset(deps, offset)
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("poller.error")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
        if once:
            break
        await asyncio.sleep(0.2)


async def _main() -> None:
    verify_constitution()
    from core.config import get_settings
    from core.deps import Deps

    deps = Deps(get_settings())
    if deps.settings.owner_telegram_id:
        async with deps.session_factory() as session:
            await deps.auth.ensure_owner(session, telegram_id=deps.settings.owner_telegram_id)
            await session.commit()
    await run_poller(deps)


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
