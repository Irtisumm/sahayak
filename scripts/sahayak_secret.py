"""Private operator CLI for owner-scoped provider credentials."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import secrets
import sys
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import NoReturn, TextIO

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import Settings, get_settings
from core.db.models import Secret, User
from core.db.session import build_session_factory
from core.security.crypto import (
    SecretVault,
    SecretVaultError,
    _parse_envelope,
    parse_master_key,
)

PURPOSE = "llm_provider"
_SECRET_SCHEMES = {"secret", "vault"}
_SECRET_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")
SecretReader = Callable[[str], str]
SessionFactoryBuilder = Callable[[str], async_sessionmaker[AsyncSession]]


class OperatorError(Exception):
    """Safe operator-facing error without credential or DB details."""


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        raise OperatorError(
            "invalid command arguments; credentials must be entered only at the hidden prompt"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        description="Manage private Sahayak vault credentials.",
        epilog=(
            "Preferred: onboard --owner <owner-uuid> [--label <name>]. "
            "Credentials are entered at a hidden terminal prompt, never as arguments. "
            "Use store as the recovery command."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, parser_class=_SafeArgumentParser
    )

    onboard = subparsers.add_parser("onboard", help="guided one-shot secure credential setup")
    onboard.add_argument("--owner", help="owner UUID (prompted if omitted)")
    onboard.add_argument("--label", default="llm-provider", help="safe display label")
    onboard.add_argument("--reference", help="optional vault reference; generated when omitted")

    store = subparsers.add_parser("store", help="recovery: store a new provider credential")
    store.add_argument("--owner", help="owner UUID (prompted if omitted)")
    store.add_argument("--label", required=True, help="operator-facing credential label")
    store.add_argument("--reference", help="optional vault reference; generated when omitted")

    listing = subparsers.add_parser("list", help="list provider credential metadata")
    listing.add_argument("--owner", help="owner UUID (prompted if omitted)")

    rotate = subparsers.add_parser("rotate", help="replace a provider credential")
    rotate.add_argument("--owner", help="owner UUID (prompted if omitted)")
    rotate.add_argument("--reference", required=True, help="vault reference to replace")

    revoke = subparsers.add_parser("revoke", help="revoke a provider credential")
    revoke.add_argument("--owner", help="owner UUID (prompted if omitted)")
    revoke.add_argument("--reference", required=True, help="vault reference to revoke")
    return parser


def _owner_id(value: str | None, stdin: TextIO, output: TextIO, *, guided: bool) -> uuid.UUID:
    if value is None and guided:
        print("Owner UUID (not a secret): ", end="", file=output, flush=True)
        try:
            candidate = stdin.readline().strip()
        finally:
            print(file=output)
    else:
        candidate = value if value is not None else stdin.readline().strip()
    try:
        return uuid.UUID(candidate)
    except (ValueError, TypeError, AttributeError):
        raise OperatorError("a valid owner UUID is required") from None


def _reference(secret_id: str) -> str:
    return f"vault://{secret_id}"


def _secret_id(reference: str) -> str:
    scheme, separator, secret_id = reference.partition("://")
    if separator:
        if scheme not in _SECRET_SCHEMES:
            raise OperatorError("credential reference is invalid")
    else:
        secret_id = reference
    if not _SECRET_ID_PATTERN.fullmatch(secret_id):
        raise OperatorError("credential reference is invalid")
    return secret_id


def _has_purpose(secret: Secret, purpose: str = PURPOSE) -> bool:
    try:
        encoded_purpose, _, _ = _parse_envelope(secret.ciphertext)
    except SecretVaultError:
        return False
    return encoded_purpose == purpose


def _metadata(secret: Secret) -> dict[str, str | None]:
    created: datetime | None = secret.created_at
    return {
        "reference": _reference(secret.id),
        "label": secret.name,
        "id": secret.id,
        "created": created.isoformat() if created is not None else None,
    }


async def run_cli(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    session_factory_builder: SessionFactoryBuilder = build_session_factory,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    secret_reader: SecretReader | None = None,
) -> int:
    """Run one CLI action; credential input is always delegated to a hidden reader."""
    output = stdout if stdout is not None else sys.stdout
    error_output = stderr if stderr is not None else sys.stderr
    input_stream = stdin if stdin is not None else sys.stdin
    try:
        parsed = build_parser().parse_args(argv)
        guided = parsed.command == "onboard"
        if guided:
            print(
                "Secure credential setup stores only encrypted data. "
                "Never paste credentials into commands, chat, or shell history.",
                file=output,
            )
        config = settings if settings is not None else get_settings()
        key_value = config.master_encryption_key
        if not isinstance(key_value, str) or len(key_value) != 64:
            raise OperatorError("MASTER_ENCRYPTION_KEY must be exactly 32 bytes encoded as hex")
        try:
            key = parse_master_key(key_value)
        except SecretVaultError:
            raise OperatorError(
                "MASTER_ENCRYPTION_KEY must be exactly 32 bytes encoded as hex"
            ) from None

        # Validate the key before creating a factory or opening a database connection.
        owner_id = _owner_id(parsed.owner, input_stream, output, guided=guided)
        factory = session_factory_builder(config.database_url)
        async with factory() as session:
            owner = await session.scalar(
                select(User.id).where(User.id == owner_id, User.role == "owner")
            )
            if owner is None:
                raise OperatorError("the supplied UUID is not a registered owner")

            vault = SecretVault(session, key)
            if parsed.command in {"onboard", "store"}:
                reference = (
                    _secret_id(parsed.reference) if parsed.reference else secrets.token_hex(16)
                )
                credential = _read_credential(secret_reader)
                await vault.store(reference, owner_id, parsed.label, credential, PURPOSE)
                await session.commit()
                row = await session.get(Secret, reference)
                if row is None:
                    raise OperatorError("credential operation failed")
                _write_metadata(output, row)
            elif parsed.command == "list":
                records = (
                    await session.scalars(
                        select(Secret).where(Secret.user_id == owner_id).order_by(Secret.id)
                    )
                ).all()
                for row in records:
                    if _has_purpose(row):
                        _write_metadata(output, row)
            elif parsed.command == "rotate":
                reference = _secret_id(parsed.reference)
                row = await session.get(Secret, reference)
                if row is None or row.user_id != owner_id or not _has_purpose(row):
                    raise OperatorError("credential reference was not found for this owner")
                credential = _read_credential(secret_reader)
                await vault.store(reference, owner_id, row.name, credential, PURPOSE)
                await session.commit()
                row = await session.get(Secret, reference)
                if row is None:
                    raise OperatorError("credential operation failed")
                _write_metadata(output, row)
            elif parsed.command == "revoke":
                reference = _secret_id(parsed.reference)
                row = await session.get(Secret, reference)
                if row is None or row.user_id != owner_id or not _has_purpose(row):
                    raise OperatorError("credential reference was not found for this owner")
                metadata = _metadata(row)
                if not await vault.revoke(reference, owner_id):
                    raise OperatorError("credential reference was not found for this owner")
                await session.commit()
                _write_metadata_dict(output, metadata)
            return 0
    except (OperatorError, SecretVaultError, ValueError) as exc:
        message = str(exc) if isinstance(exc, OperatorError) else "credential operation failed"
        print(f"Error: {message}", file=error_output)
        return 2
    except Exception:
        print("Error: credential operation failed", file=error_output)
        return 2


def _read_credential(secret_reader: SecretReader | None) -> str:
    reader = secret_reader if secret_reader is not None else getpass.getpass
    value = reader("Credential: ")
    if not isinstance(value, str) or not value:
        raise OperatorError("a non-empty credential is required")
    return value


def _write_metadata(output: TextIO, secret: Secret) -> None:
    _write_metadata_dict(output, _metadata(secret))


def _write_metadata_dict(output: TextIO, data: dict[str, str | None]) -> None:
    print(json.dumps(data, sort_keys=True), file=output)


def main() -> None:
    raise SystemExit(asyncio.run(run_cli()))


if __name__ == "__main__":
    main()
