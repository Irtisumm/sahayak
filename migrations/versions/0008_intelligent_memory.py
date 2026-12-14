"""add intelligent memory tables (structured facts + episodes)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13

Additive only: creates ``memory_facts`` and ``memory_episodes``. No existing
table is altered, so the previous build can still read the database unchanged.

Postgres-targeted like 0006/0007 (the SQLite LITE path uses
``Base.metadata.create_all``). NOT applied to the live production database.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.create_table(
        "memory_facts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("value_type", sa.Text(), nullable=False, server_default="text"),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.9"),
        sa.Column("status", sa.Text(), nullable=False, server_default="active"),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("source_text", sa.Text(), nullable=True),
        sa.Column("source_kind", sa.Text(), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_by", sa.BigInteger(), nullable=True),
        sa.Column("dedupe_hash", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'forgotten', 'expired')",
            name="ck_memory_facts_status",
        ),
    )
    op.create_index("ix_memory_facts_user_status", "memory_facts", ["user_id", "status"])
    op.create_index("ix_memory_facts_user_key", "memory_facts", ["user_id", "key"])
    op.create_index("ix_memory_facts_dedupe", "memory_facts", ["user_id", "dedupe_hash"])
    # One active value per (user, key); history rows are unaffected.
    op.create_index(
        "uq_memory_facts_active_key",
        "memory_facts",
        ["user_id", "key"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "memory_episodes",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False, server_default="event"),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("salience", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("keywords", sa.Text(), nullable=True),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dedupe_hash", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint(
            "kind IN ('event', 'task_outcome', 'project', 'lesson', 'experience')",
            name="ck_memory_episodes_kind",
        ),
        sa.UniqueConstraint("user_id", "dedupe_hash", name="uq_memory_episodes_dedupe"),
    )
    op.create_index("ix_memory_episodes_user", "memory_episodes", ["user_id", "salience"])


def downgrade() -> None:
    op.drop_index("uq_memory_facts_active_key", table_name="memory_facts")
    op.drop_index("ix_memory_facts_dedupe", table_name="memory_facts")
    op.drop_index("ix_memory_facts_user_key", table_name="memory_facts")
    op.drop_index("ix_memory_facts_user_status", table_name="memory_facts")
    op.drop_table("memory_facts")
    op.drop_index("ix_memory_episodes_user", table_name="memory_episodes")
    op.drop_table("memory_episodes")
