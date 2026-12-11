"""Job queue abstraction.

Two implementations of the same shape:

- ``ArqQueue`` — Redis-backed (production). Needs ``redis<6`` (arq's constraint).
- ``InlineQueue`` — runs the registered coroutine in-process via
  ``asyncio.create_task`` (tests + LITE MODE).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import structlog

from core.config import Settings

log = structlog.get_logger("core.queue")


class JobQueue(Protocol):
    async def enqueue(self, job_name: str, **kwargs: Any) -> str:
        """Enqueue a job; returns an opaque job id."""

    async def close(self) -> None:
        """Release resources."""


class InlineQueue:
    """Run jobs in the same event loop (synchronous-enough for lite mode/tests)."""

    def __init__(self, functions: dict[str, Callable[..., Awaitable[Any]]] | None = None) -> None:
        self.functions = functions or {}
        self._tasks: set[asyncio.Task[Any]] = set()

    async def enqueue(self, job_name: str, **kwargs: Any) -> str:
        fn = self.functions.get(job_name)
        job_id = f"inline:{job_name}:{uuid.uuid4().hex[:12]}"
        if fn is None:
            log.error("inline_queue.missing_job", job=job_name)
            return job_id
        task = asyncio.create_task(self._run(job_name, fn, kwargs), name=job_id)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job_id

    async def _run(
        self, job_name: str, fn: Callable[..., Awaitable[Any]], kwargs: dict[str, Any]
    ) -> None:
        try:
            await fn(**kwargs)
        except Exception:
            log.exception("inline_queue.job_failed", job=job_name)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


class ArqQueue:
    def __init__(self, redis_settings: Any) -> None:
        self._redis_settings = redis_settings
        self._pool: Any = None

    async def enqueue(self, job_name: str, **kwargs: Any) -> str:
        import arq

        if self._pool is None:
            self._pool = await arq.create_pool(self._redis_settings)
        job = await self._pool.enqueue_job(job_name, **kwargs)
        return str(job.job_id)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def build_queue(settings: Settings) -> JobQueue:
    if settings.queue_backend == "arq":
        from arq.connections import RedisSettings

        return ArqQueue(RedisSettings.from_dsn(settings.redis_url))
    return InlineQueue()
