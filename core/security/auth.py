"""Authentication, owner allowlist, and rejection audit (PROJECT_PLAN.md 4.6)."""

from __future__ import annotations

import time

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import AuditLog, ChannelIdentity, User

log = structlog.get_logger("core.security.auth")

_REJECT_RATE_SECONDS = 60.0


class AuthService:
    def __init__(self) -> None:
        self._last_rejected: dict[str, float] = {}

    async def ensure_owner(
        self, session: AsyncSession, *, telegram_id: str, display_name: str = "Owner"
    ) -> User:
        """Idempotently upsert the owner user + Telegram identity (allowlisted)."""
        identity = await session.scalar(
            select(ChannelIdentity).where(
                ChannelIdentity.channel == "telegram",
                ChannelIdentity.channel_user_id == telegram_id,
            )
        )
        if identity is not None:
            user = await session.get(User, identity.user_id)
            if user is not None:
                if user.role != "owner":
                    user.role = "owner"
                return user

        user = User(display_name=display_name, role="owner")
        session.add(user)
        await session.flush()
        session.add(
            ChannelIdentity(
                user_id=user.id,
                channel="telegram",
                channel_user_id=telegram_id,
                allowed=True,
            )
        )
        await session.flush()
        return user

    async def resolve_allowed_identity(
        self, session: AsyncSession, channel: str, channel_user_id: str
    ) -> ChannelIdentity | None:
        return await session.scalar(
            select(ChannelIdentity).where(
                ChannelIdentity.channel == channel,
                ChannelIdentity.channel_user_id == channel_user_id,
                ChannelIdentity.allowed.is_(True),
            )
        )

    async def record_rejected(
        self, session: AsyncSession, channel: str, channel_user_id: str
    ) -> bool:
        """Add an ``auth.rejected`` audit row, rate-limited to once per minute."""
        key = f"{channel}:{channel_user_id}"
        now = time.monotonic()
        last = self._last_rejected.get(key)
        if last is not None and now - last < _REJECT_RATE_SECONDS:
            return False
        self._last_rejected[key] = now

        session.add(
            AuditLog(
                action="auth.rejected",
                target=key[:50],
                details={"channel": channel, "channel_user_id": channel_user_id[:50]},
            )
        )
        log.warning("auth.rejected", channel=channel, sender=channel_user_id)
        return True
