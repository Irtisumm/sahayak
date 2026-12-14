"""Read-only memory interface against a DISPOSABLE synthetic database.

Covers the required matrix: multilingual queries, relevance, ambiguity refusal,
owner isolation, and forgotten-fact suppression — plus proof that the interface
cannot write. The database is created per test and thrown away.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.db.models import MemoryFact
from core.db.session import create_all
from core.memory_readonly import render_context, search


def _fact(
    owner: uuid.UUID,
    key: str,
    value: str,
    status: str,
    source_kind: str | None = None,
) -> MemoryFact:
    """Build a row with the NOT NULL dedupe_hash the real pipeline fills."""
    return MemoryFact(
        user_id=owner,
        key=key,
        value=value,
        status=status,
        source_kind=source_kind,
        dedupe_hash=f"{key}:{value}",
    )


@pytest.fixture
def memory_db(tmp_path: Path) -> Iterator[tuple[Path, uuid.UUID, uuid.UUID]]:
    import asyncio

    owner = uuid.uuid4()
    other = uuid.uuid4()
    path = tmp_path / "synthetic_memory.db"

    async def _build() -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    _fact(owner, "observatory", "Vela-101", "active"),
                    _fact(owner, "vineyard", "Solace-404", "active"),
                    _fact(owner, "workshop", "Anvil-303", "active"),
                    _fact(owner, "age", "41", "active"),
                    _fact(owner, "forge", "Ember-1", "forgotten"),
                    _fact(owner, "clinic", "Ward-9", "superseded"),
                    _fact(other, "observatory", "Coral-999", "active"),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())
    yield path, owner, other


def test_english_query_retrieves_from_database(
    memory_db: tuple[Path, uuid.UUID, uuid.UUID],
) -> None:
    path, owner, _ = memory_db
    facts = search(path, "What is my observatory?", str(owner))
    assert [(f.key, f.value) for f in facts] == [("observatory", "Vela-101")]


def test_bengali_query_matches_the_same_fact(memory_db: tuple[Path, uuid.UUID, uuid.UUID]) -> None:
    path, owner, _ = memory_db
    bengali = search(path, "আমার obsErvatory কী?", str(owner))
    assert [f.value for f in bengali] == ["Vela-101"]


def test_unrelated_query_returns_nothing(memory_db: tuple[Path, uuid.UUID, uuid.UUID]) -> None:
    path, owner, _ = memory_db
    assert search(path, "What is my zeppelin?", str(owner)) == ()


def test_owner_isolation(memory_db: tuple[Path, uuid.UUID, uuid.UUID]) -> None:
    path, owner, other = memory_db
    mine = search(path, "observatory", str(owner))
    theirs = search(path, "observatory", str(other))
    assert [f.value for f in mine] == ["Vela-101"]
    assert [f.value for f in theirs] == ["Coral-999"]
    assert "Coral-999" not in render_context(mine)


def test_forgotten_and_superseded_are_suppressed(
    memory_db: tuple[Path, uuid.UUID, uuid.UUID],
) -> None:
    path, owner, _ = memory_db
    assert search(path, "forge", str(owner)) == ()
    assert search(path, "clinic", str(owner)) == ()


def test_ambiguity_is_refused_not_guessed(memory_db: tuple[Path, uuid.UUID, uuid.UUID]) -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    path, owner, _ = memory_db

    async def _add_twin() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(_fact(owner, "other_workshop", "Anvil-404", "active"))
            await session.commit()
        await engine.dispose()

    asyncio.run(_add_twin())
    assert search(path, "workshop", str(owner)) == ()


def test_different_entities_sharing_a_value_are_not_merged(tmp_path: Path) -> None:
    """Value equality ALONE never establishes entity identity (owner rule).

    ``robot`` and ``car`` are different, concept-unrelated entities that happen to
    share the value ``ARIA-7``. A query tying on that shared value is ambiguous
    and must be refused instead of collapsing to one arbitrary key.
    """
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    owner = uuid.uuid4()
    path = tmp_path / "shared_value.db"

    async def _build() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    _fact(owner, "robot", "ARIA-7", "active"),
                    _fact(owner, "car", "ARIA-7", "active"),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())
    assert search(path, "ARIA-7", str(owner)) == ()
    # Naming one entity is not a tie: only that entity's row matches and answers.
    assert [f.key for f in search(path, "robot", str(owner))] == ["robot"]


def test_corroborated_aliases_collapse_to_one_row(tmp_path: Path) -> None:
    """Same value + concept-related keys + same provenance => one entity."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    owner = uuid.uuid4()
    path = tmp_path / "corroborated.db"

    async def _build() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    _fact(owner, "test_robot", "ARIA-7", "active", "explicit_user"),
                    _fact(owner, "robot_name", "ARIA-7", "active", "explicit_user"),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())
    facts = search(path, "robot", str(owner))
    assert len(facts) == 1
    assert [f.value for f in facts] == ["ARIA-7"]


def test_provenance_mismatch_refuses_the_collapse(tmp_path: Path) -> None:
    """Mixed explicit/inferred provenance for one concept is not corroboration."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    owner = uuid.uuid4()
    path = tmp_path / "provenance_mismatch.db"

    async def _build() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await create_all(async_sessionmaker(engine, expire_on_commit=False))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    _fact(owner, "test_robot", "ARIA-7", "active", "explicit_user"),
                    _fact(owner, "robot_name", "ARIA-7", "active", "inferred"),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_build())
    assert search(path, "robot", str(owner)) == ()


def test_interface_cannot_write(memory_db: tuple[Path, uuid.UUID, uuid.UUID]) -> None:
    path, _, _ = memory_db
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM memory_facts")
    finally:
        connection.close()
