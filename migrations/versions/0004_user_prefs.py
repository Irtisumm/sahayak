"""add user_prefs

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` and
never runs this migration). Stores learned per-user preferences
(``আমার নাম X``, ``আমি Y-এ থাকি``) as simple key/value rows.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.create_table(
        "user_prefs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("user_id", "key", name="uq_user_prefs_user_key"),
    )


def downgrade() -> None:
    op.drop_table("user_prefs")
