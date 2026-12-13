"""add event processing claims and forgetting boundary

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-13

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all``
plus a safe column-drift migration). Adds the durable processing lease to
``events`` (claim_token/claimed_at) and the forgetting boundary to
``user_prefs`` (forgotten_before_at).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE events ADD COLUMN claim_token TEXT NULL")
    op.execute("ALTER TABLE events ADD COLUMN claimed_at TIMESTAMPTZ NULL")
    op.execute("ALTER TABLE user_prefs ADD COLUMN forgotten_before_at TIMESTAMPTZ NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE user_prefs DROP COLUMN forgotten_before_at")
    op.execute("ALTER TABLE events DROP COLUMN claimed_at")
    op.execute("ALTER TABLE events DROP COLUMN claim_token")
