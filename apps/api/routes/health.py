"""Liveness and readiness probes.

- ``/health`` — process liveness (always 200 when the app is serving).
- ``/ready`` — operational readiness (checks DB + Redis).
"""

from __future__ import annotations

from fastapi import APIRouter, Response
from redis import asyncio as aioredis
from sqlalchemy import text

from core.config import get_settings
from core.db.session import get_engine

router = APIRouter(tags=["health"])


async def _check_database() -> bool:
    """Return True when the database answers ``SELECT 1``."""
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _check_redis() -> bool:
    """Return True when Redis answers ``PING``."""
    client = aioredis.from_url(get_settings().redis_url, socket_connect_timeout=1)
    try:
        await client.ping()
        return True
    except Exception:
        return False
    finally:
        await client.close()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
async def ready(response: Response) -> dict[str, object]:
    db_ok = await _check_database()
    redis_ok = await _check_redis()
    ready_flag = db_ok and redis_ok

    if not ready_flag:
        response.status_code = 503

    return {
        "status": "ready" if ready_flag else "not_ready",
        "checks": {
            "database": "ok" if db_ok else "unavailable",
            "redis": "ok" if redis_ok else "unavailable",
        },
    }
