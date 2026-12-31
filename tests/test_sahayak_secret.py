"""Tests for private operator access to the encrypted credential vault."""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from scripts.sahayak_secret import run_cli
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from core.config import Settings
from core.db.base import Base
from core.db.models import AuditLog, Secret, User
from core.security.crypto import SecretVault

KEY = bytes(range(32)).hex()
OWNER = uuid.UUID("d504b690-9f74-48c5-8d03-74a21942072d")
MEMBER = uuid.UUID("3d1f0709-031a-4f50-bfa9-67d67e811352")
REFERENCE = "operator-test-key-01"
REFERENCE_URI = f"vault://{REFERENCE}"
OTHER_REFERENCE = "secret://other-purpose"
PLAINTEXT = "synthetic-never-output-credential-881c"
ROTATED = "synthetic-rotated-credential-01f2"


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncGenerator[dict[str, Any], None]:
    database_path = tmp_path / "operator-test.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(id=OWNER, display_name="Synthetic owner", role="owner"),
                User(id=MEMBER, display_name="Synthetic member", role="member"),
            ]
        )
        await session.commit()
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{database_path}", master_encryption_key=KEY
    )
    yield {"engine": engine, "factory": factory, "settings": settings}
    await engine.dispose()


async def invoke(
    harness: dict[str, Any],
    args: list[str],
    *,
    value: str | None = None,
    factory_builder: Any = None,
) -> tuple[int, str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    builder = factory_builder or (lambda _url: harness["factory"])
    result = await run_cli(
        args,
        settings=harness["settings"],
        session_factory_builder=builder,
        stdin=io.StringIO(),
        stdout=output,
        stderr=errors,
        secret_reader=(lambda _prompt: value) if value is not None else None,
    )
    return result, output.getvalue(), errors.getvalue()


async def test_store_list_hide_secret_and_owner_gate(
    harness: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with capture_logs() as events:
        result, output, _ = await invoke(
            harness,
            [
                "store",
                "--owner",
                str(OWNER),
                "--label",
                "provider-main",
                "--reference",
                REFERENCE_URI,
            ],
            value=PLAINTEXT,
        )
    assert result == 0
    assert PLAINTEXT not in output
    metadata = json.loads(output)
    assert metadata["reference"] == REFERENCE_URI
    assert metadata["label"] == "provider-main"
    assert set(metadata) == {"reference", "label", "id", "created"}

    listed, listing, _ = await invoke(harness, ["list", "--owner", str(OWNER)])
    assert listed == 0
    assert PLAINTEXT not in listing
    assert json.loads(listing)["reference"] == REFERENCE_URI

    rejected, rejected_output, rejected_error = await invoke(
        harness,
        ["store", "--owner", str(MEMBER), "--label", "member-secret"],
        value=PLAINTEXT,
    )
    assert rejected == 2
    assert PLAINTEXT not in rejected_output
    assert PLAINTEXT not in rejected_error

    async with harness["factory"]() as session:
        record = await session.get(Secret, REFERENCE)
        assert record is not None
        assert PLAINTEXT.encode() not in record.ciphertext
        audits = (await session.scalars(select(AuditLog))).all()
        assert all(PLAINTEXT not in repr(row.details) for row in audits)
    assert PLAINTEXT not in caplog.text
    assert all(PLAINTEXT not in repr(event) for event in events)
    assert PLAINTEXT not in repr(harness["settings"])


async def test_guided_onboard_prompts_for_owner_and_hidden_credential(
    harness: dict[str, Any],
) -> None:
    output = io.StringIO()
    errors = io.StringIO()
    prompts: list[str] = []

    def read_credential(prompt: str) -> str:
        prompts.append(prompt)
        return PLAINTEXT

    result = await run_cli(
        ["onboard", "--label", "guided-provider"],
        settings=harness["settings"],
        session_factory_builder=lambda _url: harness["factory"],
        stdin=io.StringIO(f"{OWNER}\n"),
        stdout=output,
        stderr=errors,
        secret_reader=read_credential,
    )
    assert result == 0
    assert not errors.getvalue()
    assert "Secure credential setup" in output.getvalue()
    assert "Owner UUID" in output.getvalue()
    assert PLAINTEXT not in output.getvalue()
    assert prompts == ["Credential: "]
    metadata = json.loads(output.getvalue().splitlines()[-1])
    assert metadata["reference"].startswith("vault://")
    async with harness["factory"]() as session:
        record = await session.get(Secret, metadata["id"])
        assert record is not None
        assert record.user_id == OWNER
        assert PLAINTEXT.encode() not in record.ciphertext


async def test_invalid_arguments_do_not_echo_raw_values(harness: dict[str, Any]) -> None:
    output = io.StringIO()
    errors = io.StringIO()
    result = await run_cli(
        ["store", "--owner", str(OWNER), "--label", "safe", "--credential", PLAINTEXT],
        settings=harness["settings"],
        session_factory_builder=lambda _url: harness["factory"],
        stdout=output,
        stderr=errors,
    )
    assert result == 2
    assert PLAINTEXT not in output.getvalue() + errors.getvalue()
    assert "invalid command arguments" in errors.getvalue()


async def test_key_rejected_before_session_factory_construction(
    harness: dict[str, Any],
) -> None:
    harness["settings"] = Settings(
        database_url="sqlite+aiosqlite:///:memory:", master_encryption_key=""
    )
    built = False

    def forbidden_builder(_url: str) -> async_sessionmaker[AsyncSession]:
        nonlocal built
        built = True
        raise AssertionError("factory must not be built for an absent key")

    result, output, error = await invoke(
        harness,
        ["list", "--owner", str(OWNER)],
        factory_builder=forbidden_builder,
    )
    assert result == 2
    assert output == ""
    assert "MASTER_ENCRYPTION_KEY" in error
    assert not built


async def test_rotation_and_revoke_persist(harness: dict[str, Any]) -> None:
    stored, _, _ = await invoke(
        harness,
        ["store", "--owner", str(OWNER), "--label", "provider-main", "--reference", REFERENCE_URI],
        value=PLAINTEXT,
    )
    assert stored == 0

    rotated, rotation_output, _ = await invoke(
        harness,
        ["rotate", "--owner", str(OWNER), "--reference", REFERENCE],
        value=ROTATED,
    )
    assert rotated == 0
    assert PLAINTEXT not in rotation_output and ROTATED not in rotation_output
    async with harness["factory"]() as session:
        assert (
            await SecretVault(session, bytes.fromhex(KEY)).resolve(REFERENCE, OWNER, "llm_provider")
            == ROTATED
        )

    revoked, revoke_output, _ = await invoke(
        harness, ["revoke", "--owner", str(OWNER), "--reference", REFERENCE]
    )
    assert revoked == 0
    assert PLAINTEXT not in revoke_output and ROTATED not in revoke_output
    async with harness["factory"]() as session:
        assert await session.get(Secret, REFERENCE) is None


async def test_list_excludes_other_secret_purposes(harness: dict[str, Any]) -> None:
    async with harness["factory"]() as session:
        await SecretVault(session, bytes.fromhex(KEY)).store(
            "secret:other-purpose", OWNER, "not-provider", "synthetic-data", "unrelated"
        )
        await session.commit()
    result, output, _ = await invoke(harness, ["list", "--owner", str(OWNER)])
    assert result == 0
    assert "other-purpose" not in output
