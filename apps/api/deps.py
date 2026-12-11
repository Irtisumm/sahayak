"""Shared FastAPI dependencies (DB session, Redis client)."""

from __future__ import annotations

from collections.abc import AsyncIterator

from redis import asyncio as aioredis

from core.config import get_settings
from core.db.session import get_session

__all__ = ["get_redis", "get_session"]


async def get_redis() -> AsyncIterator[aioredis.Redis]:
    """Yield a Redis client for the request scope."""
    client = aioredis.from_url(get_settings().redis_url, decode_responses=False)
    try:
        yield client
    finally:
        await client.close()
