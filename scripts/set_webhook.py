"""Register the Telegram webhook (webhook mode only).

Usage: ``python scripts/set_webhook.py`` — requires ``PUBLIC_BASE_URL`` and
``TELEGRAM_WEBHOOK_SECRET`` in ``.env``.
"""

from __future__ import annotations

import asyncio

from core.config import get_settings
from core.deps import Deps


async def _main() -> None:
    settings = get_settings()
    if not settings.public_base_url:
        raise SystemExit("set PUBLIC_BASE_URL in .env first")
    deps = Deps(settings)
    adapter = deps.telegram
    secret = settings.telegram_webhook_secret or ""
    url = f"{settings.public_base_url.rstrip('/')}/webhooks/telegram"
    await adapter.set_webhook(url, secret)
    print(f"webhook set → {url}")
    await deps.close()


if __name__ == "__main__":
    asyncio.run(_main())
