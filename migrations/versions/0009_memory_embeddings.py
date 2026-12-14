"""add versioned memory embeddings (semantic index)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-13

Additive only: creates ``memory_embeddings``. No existing table is altered, so a
rollback to the Phase 01B build needs no data change (that build ignores this
table entirely).

Postgres-targeted like 0006-0008 (the SQLite LITE path uses create_all). NOT
applied to the live production database.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.create_table(
        "memory_embeddings",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.BigInteger(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("vector", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint("target_kind IN ('fact', 'episode')", name="ck_memory_embeddings_kind"),
        sa.UniqueConstraint(
            "user_id",
            "target_kind",
            "target_id",
            "model_id",
            name="uq_memory_embeddings_target",
        ),
    )
    op.create_index(
        "ix_memory_embeddings_lookup", "memory_embeddings", ["user_id", "model_id", "target_kind"]
    )


def downgrade() -> None:
    op.drop_index("ix_memory_embeddings_lookup", table_name="memory_embeddings")
    op.drop_table("memory_embeddings")
