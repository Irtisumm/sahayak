"""Async engine and session factories, keyed by database URL (so a process can
host both Postgres (default) and SQLite (LITE MODE) backends)."""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from core.config import get_settings

_engines: dict[str, AsyncEngine] = {}
_factories: dict[str, async_sessionmaker[AsyncSession]] = {}


def build_engine(url: str) -> AsyncEngine:
    """Return (and cache) an async engine for ``url`` (asyncpg or aiosqlite)."""
    if url not in _engines:
        kwargs: dict[str, object] = {"future": True}
        if url.startswith("sqlite") and ":memory:" in url:
            kwargs["poolclass"] = StaticPool
        elif not url.startswith("sqlite"):
            kwargs["pool_pre_ping"] = True
        _engines[url] = create_async_engine(url, **kwargs)
    return _engines[url]


def build_session_factory(url: str) -> async_sessionmaker[AsyncSession]:
    if url not in _factories:
        _factories[url] = async_sessionmaker(build_engine(url), expire_on_commit=False)
    return _factories[url]


def get_engine() -> AsyncEngine:
    return build_engine(get_settings().database_url)


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return build_session_factory(get_settings().database_url)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped :class:`AsyncSession`."""
    async with get_session_factory()() as session:
        yield session


async def create_all(factory: async_sessionmaker[AsyncSession] | None = None) -> None:
    """Create all tables from ``Base.metadata`` (LITE MODE bootstrap)."""
    from core.db.base import Base

    session_factory = factory or get_session_factory()
    engine = session_factory.kw["bind"]
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
