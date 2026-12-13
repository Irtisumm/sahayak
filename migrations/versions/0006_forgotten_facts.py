"""add forgotten_facts tombstones

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-13

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` and
never runs this migration). Stores deletion markers for forgotten personal
facts: ONLY the normalized fact key is retained — never the forgotten value —
so retrieval can suppress the topic without retaining the information.

NOT YET APPLIED to the live Postgres database (owner approval pending; the
active LITE bot uses SQLite create_all).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.create_table(
        "forgotten_facts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("forgotten_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("user_id", "key", name="uq_forgotten_facts_user_key"),
    )


def downgrade() -> None:
    op.drop_table("forgotten_facts")
