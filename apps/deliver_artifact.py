"""Deliver one local file directly to the configured owner's Telegram chat.

Environment variables take precedence over the production ``.env`` file. Pass
``--env-file`` to use a different file. Credentials are never printed: only
presence and string length are reported. This helper performs a real send when
run; tests must use a mocked Telegram transport.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from core.channels.telegram import TelegramAdapter
from core.config import Settings

_PRODUCTION_ENV_FILE = Path(__file__).resolve().parents[2] / "sahayak" / ".env"


def _credential_status(value: str) -> str:
    state = "present" if value else "missing"
    return f"{state} (length {len(value)})"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="absolute path of the file to deliver")
    parser.add_argument("--caption", help="optional Telegram document caption")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=_PRODUCTION_ENV_FILE,
        help="dotenv file used for values not already present in the environment",
    )
    return parser


async def _deliver(args: argparse.Namespace) -> None:
    settings = Settings(_env_file=args.env_file)
    token = settings.telegram_bot_token
    chat_id = settings.owner_telegram_id
    print(f"TELEGRAM_BOT_TOKEN: {_credential_status(token)}")
    print(f"OWNER_TELEGRAM_ID: {_credential_status(chat_id)}")
    if not token or not chat_id:
        raise RuntimeError("Telegram bot token and owner chat id must be configured")

    path = args.path.expanduser().resolve(strict=True)
    adapter = TelegramAdapter(token, settings.telegram_api_base)
    try:
        await adapter.send_document(chat_id, path, caption=args.caption)
    finally:
        await adapter.aclose()
    print(f"Document sent: {path.name}")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        asyncio.run(_deliver(args))
    except Exception as exc:
        # Exception text can contain a request URL (and therefore the token).
        print(f"Delivery failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
