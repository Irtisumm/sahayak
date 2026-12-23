"""Focused tests for authenticated secret encryption and persistence."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from core.db.base import Base
from core.db.models import AuditLog, Secret, User
from core.security.crypto import (
    MasterKeyError,
    SecretIntegrityError,
    SecretNotFound,
    SecretVault,
    decrypt_secret,
    encrypt_secret,
    parse_master_key,
)

KEY = bytes(range(32))
ROTATED_KEY = bytes(reversed(range(32)))
OWNER = uuid.UUID("bedc87db-4bd1-4568-a86b-8fe36842a1fc")
OTHER_OWNER = uuid.UUID("e019139b-7b1f-4ee3-90be-8cbd1b685b9f")
SECRET_ID = "secret://vault/primary"
PURPOSE = "llm_provider"
PLAINTEXT = "credential-value-never-log-7f2a"


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(id=OWNER, display_name="Vault owner", role="owner"),
                User(id=OTHER_OWNER, display_name="Other owner", role="member"),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


def test_master_key_missing_or_invalid_fails_closed() -> None:
    for invalid in (None, "", "short", "x" * 32, bytes(31), bytes(33), "not base64!"):
        with pytest.raises(MasterKeyError) as error:
            parse_master_key(invalid)
        assert PLAINTEXT not in str(error.value)
    assert parse_master_key(KEY.hex()) == KEY


def test_envelope_roundtrip_and_is_versioned() -> None:
    envelope = encrypt_secret(PLAINTEXT, SECRET_ID, OWNER, PURPOSE, KEY)
    assert envelope.startswith(b"SVLT\x01")
    assert PLAINTEXT.encode() not in envelope
    assert decrypt_secret(envelope, SECRET_ID, OWNER, PURPOSE, KEY) == PLAINTEXT


def test_aad_tamper_and_scope_mismatch_are_rejected() -> None:
    envelope = encrypt_secret(PLAINTEXT, SECRET_ID, OWNER, PURPOSE, KEY)
    for secret_id, owner, purpose in (
        ("secret://llm/other", OWNER, PURPOSE),
        (SECRET_ID, OTHER_OWNER, PURPOSE),
        (SECRET_ID, OWNER, "different-purpose"),
    ):
        with pytest.raises(SecretIntegrityError) as error:
            decrypt_secret(envelope, secret_id, owner, purpose, KEY)
        assert PLAINTEXT not in str(error.value)


def test_ciphertext_tamper_is_rejected() -> None:
    envelope = bytearray(encrypt_secret(PLAINTEXT, SECRET_ID, OWNER, PURPOSE, KEY))
    envelope[-1] ^= 0x80
    with pytest.raises(SecretIntegrityError):
        decrypt_secret(bytes(envelope), SECRET_ID, OWNER, PURPOSE, KEY)


async def test_vault_crud_revoke_and_audit_redaction(db_session: AsyncSession) -> None:
    vault = SecretVault(db_session, KEY)
    with capture_logs() as captured:
        await vault.store(SECRET_ID, OWNER, "primary", PLAINTEXT, PURPOSE)
        await db_session.commit()

    assert all(PLAINTEXT not in repr(event) for event in captured)
    assert await vault.resolve(SECRET_ID, OWNER, PURPOSE) == PLAINTEXT
    record = await db_session.get(Secret, SECRET_ID)
    assert record is not None
    assert PLAINTEXT.encode() not in record.ciphertext

    # Replacing the value under the same reference updates the existing row.
    replacement = "new-credential-never-log-3be9"
    await vault.store(SECRET_ID, OWNER, "primary", replacement, PURPOSE)
    await db_session.commit()
    assert await vault.resolve(SECRET_ID, OWNER, PURPOSE) == replacement

    with pytest.raises(SecretNotFound):
        await vault.resolve(SECRET_ID, OTHER_OWNER, PURPOSE)

    audits = (await db_session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    assert [row.action for row in audits] == ["secret.created", "secret.replaced"]
    assert all(
        replacement not in str(row.details) and PLAINTEXT not in str(row.details) for row in audits
    )
    assert all("ciphertext" not in str(row.details).lower() for row in audits)

    assert await vault.revoke(SECRET_ID, OWNER) is True
    await db_session.commit()
    assert await db_session.get(Secret, SECRET_ID) is None
    assert await vault.revoke(SECRET_ID, OWNER) is False
    audits = (await db_session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    assert audits[-1].action == "secret.revoked"
    assert all(replacement not in str(row.details) for row in audits)


async def test_rotation_decrypts_and_reencrypts_records(db_session: AsyncSession) -> None:
    old_vault = SecretVault(db_session, KEY)
    await old_vault.store(SECRET_ID, OWNER, "primary", PLAINTEXT, PURPOSE)
    await old_vault.store("secret://llm/secondary", OWNER, "secondary", "second-value", PURPOSE)
    await db_session.commit()

    count = await old_vault.rotate(KEY, ROTATED_KEY, owner_id=OWNER)
    await db_session.commit()
    assert count == 2

    new_vault = SecretVault(db_session, ROTATED_KEY)
    assert await new_vault.resolve(SECRET_ID, OWNER, PURPOSE) == PLAINTEXT
    assert await new_vault.resolve("secret://llm/secondary", OWNER, PURPOSE) == "second-value"
    with pytest.raises(SecretIntegrityError):
        await old_vault.resolve(SECRET_ID, OWNER, PURPOSE)

    audits = (await db_session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    rotations = [row for row in audits if row.action == "secret.rotated"]
    assert len(rotations) == 2
    assert all(
        PLAINTEXT not in str(row.details) and "second-value" not in str(row.details)
        for row in audits
    )
