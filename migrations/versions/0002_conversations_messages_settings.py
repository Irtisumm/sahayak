"""add conversations, messages, settings + reconcile PK names

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-12

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` and
never runs this migration). The PK renames are guarded by a dialect check as
required.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql

# Tables created by 0001 with an auto-named ``<table>_pkey`` that must be
# renamed to the naming-convention ``pk_<table>``.
_PK_TABLES = [
    "users",
    "channel_identities",
    "events",
    "tasks",
    "task_steps",
    "tool_calls",
    "approvals",
    "memories",
    "skills",
    "skill_versions",
    "skill_runs",
    "demonstrations",
    "demo_events",
    "reflections",
    "improvement_proposals",
    "schedules",
    "secrets",
    "outbox",
    "audit_logs",
]


def _reconcile_pk_names(backwards: bool = False) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    for table in _PK_TABLES:
        old, new = (
            ("pk_" + table, table + "_pkey") if backwards else (table + "_pkey", "pk_" + table)
        )
        op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new}")


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_conversations_user_id_users", ondelete="CASCADE"),
        ),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("last_message_at", sa.DateTime(timezone=True)),
        sa.Column("context_reset_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("channel", "chat_id", name="uq_conversations_channel_chat"),
        sa.CheckConstraint(
            "channel IN ('telegram', 'whatsapp', 'web')", name="ck_conversations_channel"
        ),
    )

    op.create_table(
        "messages",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "conversations.id",
                name="fk_messages_conversation_id_conversations",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("text", sa.Text()),
        sa.Column(
            "content", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "event_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("events.id", name="fk_messages_event_id_events"),
        ),
        sa.Column(
            "task_id", sa.Text(), sa.ForeignKey("tasks.id", name="fk_messages_task_id_tasks")
        ),
        sa.Column("channel_message_id", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint("direction IN ('in', 'out')", name="ck_messages_direction"),
        sa.CheckConstraint("role IN ('user', 'assistant', 'system')", name="ck_messages_role"),
    )

    op.create_table(
        "settings",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.execute(
        "CREATE INDEX ix_messages_conversation_created ON messages "
        "(conversation_id, created_at DESC)"
    )

    _reconcile_pk_names(backwards=False)


def downgrade() -> None:
    _reconcile_pk_names(backwards=True)
    op.execute("DROP INDEX IF EXISTS ix_messages_conversation_created")
    op.drop_table("settings")
    op.drop_table("messages")
    op.drop_table("conversations")
