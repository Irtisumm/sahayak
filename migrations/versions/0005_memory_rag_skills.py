"""add memory provenance, chunks and skills

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` plus
a safe column-drift migration). Adds provenance to ``user_prefs`` and creates
the Step-5 ``memory_chunks`` and ``skills`` tables.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.execute("ALTER TABLE user_prefs ADD COLUMN source_text TEXT NULL")
    op.execute("ALTER TABLE user_prefs ADD COLUMN confidence DOUBLE PRECISION NULL")

    op.create_table(
        "memory_chunks",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "chunk_type", sa.Text(), nullable=False, server_default=sa.text("'conversation'")
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("keywords", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint(
            "chunk_type IN ('conversation', 'fact', 'note', 'doc')", name="ck_memory_chunks_type"
        ),
    )

    op.create_table(
        "procedural_skills",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("trigger_patterns", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb")),
        sa.Column("steps_or_tools", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb")),
        sa.Column("description", sa.Text()),
        sa.Column("success_count", sa.BigInteger(), server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("procedural_skills")
    op.drop_table("memory_chunks")
    op.execute("ALTER TABLE user_prefs DROP COLUMN confidence")
    op.execute("ALTER TABLE user_prefs DROP COLUMN source_text")
