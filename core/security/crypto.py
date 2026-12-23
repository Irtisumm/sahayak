"""Authenticated encryption and persistence for owner-scoped secrets.

The master key is supplied independently by the caller (normally from a secret
manager or ``MASTER_ENCRYPTION_KEY``); it is never read from project files.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
import struct
import uuid
from collections.abc import Iterable
from typing import Final

import structlog
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import AuditLog, Secret

log = structlog.get_logger("core.security.crypto")

_ENVELOPE_MAGIC: Final[bytes] = b"SVLT"
_ENVELOPE_VERSION: Final[int] = 1
_NONCE_LENGTH: Final[int] = 12
_TAG_LENGTH: Final[int] = 16
_MAX_PURPOSE_LENGTH: Final[int] = 1024
_SECRET_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")


class SecretVaultError(Exception):
    """Base exception with a message that never includes caller-supplied values."""


class MasterKeyError(SecretVaultError):
    """The independently supplied encryption key is missing or malformed."""


class SecretIntegrityError(SecretVaultError):
    """The envelope is malformed or its authenticated context does not match."""


class SecretNotFound(SecretVaultError):
    """The secret does not exist for the requested owner."""


class SecretConflict(SecretVaultError):
    """The requested reference or owner/name pair conflicts with another secret."""


def parse_master_key(key: bytes | str | None) -> bytes:
    """Parse a 32-byte key from bytes, 64-char hex, or canonical base64."""
    if isinstance(key, bytes):
        if len(key) == 32:
            return key
        raise MasterKeyError("master encryption key must be exactly 32 bytes")
    if not isinstance(key, str) or not key:
        raise MasterKeyError("master encryption key is required")

    try:
        if re.fullmatch(r"[0-9a-fA-F]{64}", key):
            parsed = bytes.fromhex(key)
        elif re.fullmatch(r"[A-Za-z0-9+/]{43}=", key):
            parsed = base64.b64decode(key, validate=True)
            if base64.b64encode(parsed).decode("ascii") != key:
                raise ValueError
        else:
            raise ValueError
    except (ValueError, binascii.Error):
        raise MasterKeyError(
            "master encryption key must be 32-byte hex or canonical base64"
        ) from None
    if len(parsed) != 32:
        raise MasterKeyError("master encryption key must decode to exactly 32 bytes")
    return parsed


def encrypt_secret(
    plaintext: str,
    secret_id: str,
    owner_id: uuid.UUID | str,
    purpose: str,
    key: bytes | str,
) -> bytes:
    """Encrypt a UTF-8 credential into a versioned AES-GCM envelope."""
    parsed_key = parse_master_key(key)
    secret_id, owner, normalized_purpose = _validate_context(secret_id, owner_id, purpose)
    if not isinstance(plaintext, str) or not plaintext:
        raise SecretVaultError("secret plaintext must be a non-empty string")
    try:
        payload = plaintext.encode("utf-8", errors="strict")
        purpose_bytes = normalized_purpose.encode("utf-8", errors="strict")
    except UnicodeError:
        raise SecretVaultError("secret data must be valid UTF-8") from None

    nonce = secrets.token_bytes(_NONCE_LENGTH)
    aad = _associated_data(secret_id, owner, normalized_purpose)
    ciphertext = AESGCM(parsed_key).encrypt(nonce, payload, aad)
    return (
        _ENVELOPE_MAGIC
        + bytes((_ENVELOPE_VERSION,))
        + nonce
        + struct.pack("!H", len(purpose_bytes))
        + purpose_bytes
        + ciphertext
    )


def decrypt_secret(
    envelope: bytes,
    secret_id: str,
    owner_id: uuid.UUID | str,
    purpose: str,
    key: bytes | str,
) -> str:
    """Authenticate envelope metadata and decrypt a UTF-8 credential."""
    parsed_key = parse_master_key(key)
    secret_id, owner, normalized_purpose = _validate_context(secret_id, owner_id, purpose)
    encoded_purpose, nonce, ciphertext = _parse_envelope(envelope)
    if encoded_purpose != normalized_purpose:
        raise SecretIntegrityError("secret authentication failed")
    try:
        plaintext = AESGCM(parsed_key).decrypt(
            nonce,
            ciphertext,
            _associated_data(secret_id, owner, normalized_purpose),
        )
        return plaintext.decode("utf-8", errors="strict")
    except (InvalidTag, UnicodeError, ValueError):
        raise SecretIntegrityError("secret authentication failed") from None


def _parse_envelope(envelope: bytes) -> tuple[str, bytes, bytes]:
    if (
        not isinstance(envelope, bytes)
        or len(envelope) < len(_ENVELOPE_MAGIC) + 1 + 12 + 2 + _TAG_LENGTH
    ):
        raise SecretIntegrityError("secret envelope is invalid")
    if envelope[:4] != _ENVELOPE_MAGIC or envelope[4] != _ENVELOPE_VERSION:
        raise SecretIntegrityError("secret envelope version is unsupported")
    nonce_start = 5
    nonce_end = nonce_start + _NONCE_LENGTH
    purpose_length_end = nonce_end + 2
    purpose_length = struct.unpack("!H", envelope[nonce_end:purpose_length_end])[0]
    purpose_end = purpose_length_end + purpose_length
    if (
        purpose_length == 0
        or purpose_length > _MAX_PURPOSE_LENGTH
        or purpose_end + _TAG_LENGTH > len(envelope)
    ):
        raise SecretIntegrityError("secret envelope is invalid")
    try:
        encoded_purpose = envelope[purpose_length_end:purpose_end].decode("utf-8", errors="strict")
    except UnicodeError:
        raise SecretIntegrityError("secret envelope is invalid") from None
    return encoded_purpose, envelope[nonce_start:nonce_end], envelope[purpose_end:]


def _validate_context(
    secret_id: str, owner_id: uuid.UUID | str, purpose: str
) -> tuple[str, str, str]:
    if not isinstance(secret_id, str) or not _SECRET_ID_RE.fullmatch(secret_id):
        raise SecretVaultError("secret reference is invalid")
    try:
        owner = str(owner_id if isinstance(owner_id, uuid.UUID) else uuid.UUID(owner_id))
    except (ValueError, TypeError, AttributeError):
        raise SecretVaultError("secret owner is invalid") from None
    if not isinstance(purpose, str) or not purpose.strip():
        raise SecretVaultError("secret purpose is invalid")
    try:
        purpose_length = len(purpose.encode("utf-8", errors="strict"))
    except UnicodeError:
        raise SecretVaultError("secret purpose is invalid") from None
    if purpose_length > _MAX_PURPOSE_LENGTH:
        raise SecretVaultError("secret purpose is invalid")
    return secret_id, owner, purpose


def _associated_data(secret_id: str, owner_id: str, purpose: str) -> bytes:
    return json.dumps(
        {
            "version": _ENVELOPE_VERSION,
            "secret_id": secret_id,
            "owner_id": owner_id,
            "purpose": purpose,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


class SecretVault:
    """Owner-scoped async persistence; transaction commits remain caller-owned."""

    def __init__(self, session: AsyncSession, key: bytes | str) -> None:
        self._session = session
        self._key = parse_master_key(key)

    async def store(
        self,
        secret_id: str,
        owner_id: uuid.UUID | str,
        name: str,
        plaintext: str,
        purpose: str,
    ) -> str:
        """Add or replace a secret owned by ``owner_id`` and return its reference."""
        secret_id, owner, normalized_purpose = _validate_context(secret_id, owner_id, purpose)
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise SecretVaultError("secret name is invalid")
        ciphertext = encrypt_secret(plaintext, secret_id, owner, normalized_purpose, self._key)
        owner_uuid = uuid.UUID(owner)
        existing = await self._session.get(Secret, secret_id)
        if existing is not None and existing.user_id != owner_uuid:
            raise SecretNotFound("secret does not exist for this owner")
        name_conflict = await self._session.scalar(
            select(Secret.id).where(
                Secret.user_id == owner_uuid,
                Secret.name == name,
                Secret.id != secret_id,
            )
        )
        if name_conflict is not None:
            raise SecretConflict("secret name is already in use")

        if existing is None:
            self._session.add(
                Secret(id=secret_id, user_id=owner_uuid, name=name, ciphertext=ciphertext)
            )
            action = "secret.created"
        else:
            existing.name = name
            existing.ciphertext = ciphertext
            action = "secret.replaced"
        self._audit(action, secret_id, owner, name, normalized_purpose)
        await self._session.flush()
        log.info(action, owner_id=owner)
        return secret_id

    async def resolve(self, secret_id: str, owner_id: uuid.UUID | str, purpose: str) -> str:
        """Resolve and authenticate a secret for its owner and intended purpose."""
        secret_id, owner, normalized_purpose = _validate_context(secret_id, owner_id, purpose)
        record = await self._owned_secret(secret_id, owner, required=True)
        if record is None:
            raise SecretNotFound("secret does not exist for this owner")
        return decrypt_secret(record.ciphertext, secret_id, owner, normalized_purpose, self._key)

    async def revoke(self, secret_id: str, owner_id: uuid.UUID | str) -> bool:
        """Delete the secret row and record a value-free revocation audit event."""
        secret_id, owner, _ = _validate_context(secret_id, owner_id, "revocation")
        record = await self._owned_secret(secret_id, owner, required=False)
        if record is None:
            return False
        name = record.name
        await self._session.delete(record)
        self._audit("secret.revoked", secret_id, owner, name, None)
        await self._session.flush()
        log.info("secret.revoked", secret_id=secret_id, owner_id=owner)
        return True

    async def rotate(
        self,
        old_key: bytes | str,
        new_key: bytes | str,
        *,
        owner_id: uuid.UUID | str | None = None,
    ) -> int:
        """Re-encrypt all or one owner's secrets atomically within the caller's transaction.

        The envelope stores only the purpose metadata needed for authenticated
        decryption and rotation. Construct a vault with ``new_key`` after the
        surrounding transaction commits.
        """
        old_key_bytes = parse_master_key(old_key)
        new_key_bytes = parse_master_key(new_key)
        owner: str | None = None
        if owner_id is not None:
            try:
                owner = str(owner_id if isinstance(owner_id, uuid.UUID) else uuid.UUID(owner_id))
            except (ValueError, TypeError, AttributeError):
                raise SecretVaultError("secret owner is invalid") from None

        statement = select(Secret).order_by(Secret.id)
        if owner is not None:
            statement = statement.where(Secret.user_id == uuid.UUID(owner))
        records: Iterable[Secret] = (await self._session.scalars(statement)).all()
        count = 0
        for record in records:
            if record.user_id is None:
                raise SecretIntegrityError("secret owner is missing")
            record_owner = str(record.user_id)
            encoded_purpose, _, _ = _parse_envelope(record.ciphertext)
            plaintext = decrypt_secret(
                record.ciphertext, record.id, record_owner, encoded_purpose, old_key_bytes
            )
            record.ciphertext = encrypt_secret(
                plaintext, record.id, record_owner, encoded_purpose, new_key_bytes
            )
            self._audit("secret.rotated", record.id, record_owner, record.name, encoded_purpose)
            count += 1
        await self._session.flush()
        log.info("secret.rotation_completed", count=count, owner_id=owner)
        return count

    async def _owned_secret(
        self, secret_id: str, owner_id: str, *, required: bool = True
    ) -> Secret | None:
        record = await self._session.get(Secret, secret_id)
        if record is None or record.user_id != uuid.UUID(owner_id):
            if required:
                raise SecretNotFound("secret does not exist for this owner")
            return None
        return record

    def _audit(
        self,
        action: str,
        secret_id: str,
        owner_id: str,
        name: str,
        purpose: str | None,
    ) -> None:
        details: dict[str, str] = {"secret_id": secret_id, "name": name, "owner_id": owner_id}
        if purpose is not None:
            details["purpose"] = purpose
        self._session.add(
            AuditLog(action=action, actor=owner_id, target=secret_id, details=details)
        )
