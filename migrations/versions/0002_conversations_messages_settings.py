"""add conversations, messages, settings + reconcile PK names

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-12

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` and
never runs this migration). The PK renames are guarded by a dialect check and
are **inspect-based**: every actual constraint name is read before renaming, so
a database whose keys already carry the ``pk_<table>`` convention names (what
0001 produces) is left untouched — a blind rename can never fail with
``constraint ... does not exist`` again. The downgrade does **not** rename
anything: 0001 natively produces ``pk_<table>``, so it only verifies the names
and hard-errors on anything unexpected.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql

# Tables created by 0001 whose primary keys must carry the naming-convention
# name ``pk_<table>`` (``core/db/base.py``). Alembic already applies this
# convention from ``target_metadata``, so on a database migrated by 0001 every
# name here is already correct and this step is a no-op — it exists purely as
# an inspect-first safety net for databases whose PKs were auto-named
# ``<table>_pkey`` by other tooling.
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


class _PKInspector(Protocol):
    """Minimal surface of ``sqlalchemy.Inspector`` used by ``_rename_pk_constraints``."""

    def get_pk_constraint(self, table_name: str) -> Mapping[str, Any]: ...


def _rename_pk_constraints(
    inspector: _PKInspector,
    execute: Callable[[str], None],
    tables: Sequence[str],
) -> None:
    """Upgrade: rename PK constraints to ``pk_<table>``, inspecting each actual
    name first.

    A blind ``RENAME CONSTRAINT <table>_pkey`` crashed on databases where 0001
    already produced conventionally named keys (``constraint "users_pkey" for
    table "users" does not exist``). Each table is therefore:

    - skipped when it already carries ``pk_<table>`` (no-op),
    - renamed when it carries ``<table>_pkey``,
    - a hard error when the primary key is missing or has an unexpected name —
      never a blind rename.
    """
    for table in tables:
        constraint = inspector.get_pk_constraint(table) or {}
        current = constraint.get("name")
        expected = f"pk_{table}"
        legacy = f"{table}_pkey"
        if current == expected:
            continue
        if current is None:
            raise RuntimeError(
                f"table '{table}' has no primary key constraint; expected "
                f"'{expected}' or '{legacy}' — cannot reconcile PK names"
            )
        if current != legacy:
            raise RuntimeError(
                f"table '{table}' has primary key '{current}'; expected "
                f"'{expected}' or '{legacy}' — refusing to blind-rename; fix the "
                f"constraint name before migrating"
            )
        execute(f"ALTER TABLE {table} RENAME CONSTRAINT {legacy} TO {expected}")


def _verify_pk_names(inspector: _PKInspector, tables: Sequence[str]) -> None:
    """Downgrade: verify-only no-op.

    0001 natively creates ``pk_<table>`` primary keys and the upgrade path
    converts any legacy ``<table>_pkey`` names, so a database at revision 0001
    must carry ``pk_<table>`` everywhere. Re-inventing ``<table>_pkey`` names
    on downgrade would leave the schema in a state 0001 never produced, so
    nothing is renamed here — any other name is an inconsistent database and
    fails loudly instead.
    """
    for table in tables:
        current = (inspector.get_pk_constraint(table) or {}).get("name")
        expected = f"pk_{table}"
        if current != expected:
            raise RuntimeError(
                f"table '{table}' has primary key '{current}'; expected "
                f"'{expected}' — downgrade refuses to invent '{table}_pkey'; "
                f"fix the constraint name before downgrading"
            )


def _reconcile_pk_names(backwards: bool = False) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    inspector = sa.inspect(op.get_bind())
    if backwards:
        _verify_pk_names(inspector, _PK_TABLES)
    else:
        _rename_pk_constraints(inspector, op.execute, _PK_TABLES)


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
