"""initial schema — all tables from PROJECT_PLAN.md 6.3 + indexes from 6.4

Revision ID: 0001
Revises:
Create Date: 2026-12-12

Notes:
- ``conversations`` / ``messages`` / ``settings`` appear in section 6.1/6.2 but
  have no DDL in 6.3, so they are intentionally not created here (deferred).
- The two DESC indexes, the partial index and the HNSW vector indexes are raw
  SQL because SQLAlchemy/Alembic cannot express them portably.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

postgresql = sa.dialects.postgresql


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # ── users ────────────────────────────────────────────────────────────────
    op.create_table(
        "users",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("locale", sa.Text(), server_default=sa.text("'bn'")),
        sa.Column("timezone", sa.Text(), server_default=sa.text("'Asia/Kuala_Lumpur'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint("role IN ('owner', 'member', 'viewer')", name="ck_users_role"),
    )

    op.create_table(
        "channel_identities",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "users.id", name="fk_channel_identities_user_id_users", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("channel_user_id", sa.Text(), nullable=False),
        sa.Column("allowed", sa.Boolean(), server_default=sa.text("true")),
        sa.UniqueConstraint("channel", "channel_user_id", name="uq_channel_identities_channel"),
        sa.CheckConstraint(
            "channel IN ('telegram', 'whatsapp', 'web')", name="ck_channel_identities_channel"
        ),
    )

    op.create_table(
        "events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("channel_message_id", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'")),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("channel", "channel_message_id", name="uq_events_channel_message"),
        sa.CheckConstraint(
            "status IN ('pending', 'processed', 'ignored', 'failed')", name="ck_events_status"
        ),
    )

    op.create_table(
        "tasks",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_tasks_user_id_users"),
        ),
        sa.Column(
            "parent_task_id",
            sa.Text(),
            sa.ForeignKey("tasks.id", name="fk_tasks_parent_task_id_tasks"),
        ),
        sa.Column(
            "source_event_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("events.id", name="fk_tasks_source_event_id_events"),
        ),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("plan", postgresql.JSONB()),
        sa.Column("result", postgresql.JSONB()),
        sa.Column("error", postgresql.JSONB()),
        sa.Column("reply_channel", sa.Text()),
        sa.Column("reply_chat_id", sa.Text()),
        sa.Column("token_usage", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('queued', 'planning', 'running', 'waiting_approval', "
            "'verifying', 'succeeded', 'failed', 'cancelled')",
            name="ck_tasks_status",
        ),
    )

    op.create_table(
        "task_steps",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("tasks.id", name="fk_task_steps_task_id_tasks", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("task_id", "seq", name="uq_task_steps_task_seq"),
        sa.CheckConstraint(
            "kind IN ('thought', 'tool', 'critic', 'final')", name="ck_task_steps_kind"
        ),
    )

    op.create_table(
        "tool_calls",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "step_id",
            sa.BigInteger(),
            sa.ForeignKey(
                "task_steps.id", name="fk_tool_calls_step_id_task_steps", ondelete="CASCADE"
            ),
        ),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("args", postgresql.JSONB()),
        sa.Column("output", postgresql.JSONB()),
        sa.Column("risk", sa.Text()),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("error", sa.Text()),
    )

    op.create_table(
        "approvals",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("tasks.id", name="fk_approvals_task_id_tasks"),
        ),
        sa.Column("proposal_id", sa.Text()),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB()),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'")),
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_approvals_decided_by_users"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "kind IN ('action', 'skill_change', 'prompt_change')", name="ck_approvals_kind"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')", name="ck_approvals_status"
        ),
    )

    op.create_table(
        "memories",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_memories_user_id_users", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(768), nullable=True),
        sa.Column("importance", postgresql.REAL(), server_default=sa.text("0.5")),
        sa.Column("source", sa.Text()),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint(
            "type IN ('fact', 'preference', 'episode', 'lesson')", name="ck_memories_type"
        ),
    )

    op.create_table(
        "skills",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(768), nullable=True),
        sa.Column("active_version", sa.Integer()),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true")),
        sa.Column("origin", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint("origin IN ('manual', 'teach', 'reflection')", name="ck_skills_origin"),
    )

    op.create_table(
        "skill_versions",
        sa.Column(
            "skill_id",
            sa.Text(),
            sa.ForeignKey(
                "skills.id", name="fk_skill_versions_skill_id_skills", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("git_commit", sa.Text(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column("test_report", postgresql.JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.create_table(
        "skill_runs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("skill_id", sa.Text()),
        sa.Column("version", sa.Integer()),
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("tasks.id", name="fk_skill_runs_task_id_tasks"),
        ),
        sa.Column("success", sa.Boolean()),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["skill_id", "version"],
            ["skill_versions.skill_id", "skill_versions.version"],
            name="fk_skill_runs_skill_version",
        ),
    )

    op.create_table(
        "demonstrations",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_demonstrations_user_id_users"),
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'recording'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('recording', 'processing', 'proposed', 'done', 'aborted')",
            name="ck_demonstrations_status",
        ),
    )

    op.create_table(
        "demo_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "demo_id",
            sa.Text(),
            sa.ForeignKey(
                "demonstrations.id",
                name="fk_demo_events_demo_id_demonstrations",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('text', 'screenshot', 'browser_trace', 'file')", name="ck_demo_events_kind"
        ),
    )

    op.create_table(
        "reflections",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "task_id",
            sa.Text(),
            sa.ForeignKey("tasks.id", name="fk_reflections_task_id_tasks"),
            nullable=False,
        ),
        sa.Column("outcome", sa.Text()),
        sa.Column("analysis", postgresql.JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("task_id", name="uq_reflections_task_id"),
    )

    op.create_table(
        "improvement_proposals",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text()),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("diff", sa.Text()),
        sa.Column("test_report", postgresql.JSONB()),
        sa.Column("status", sa.Text(), server_default=sa.text("'draft'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.CheckConstraint(
            "source_kind IN ('demo', 'reflection', 'user_feedback')",
            name="ck_improvement_proposals_source_kind",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'testing', 'awaiting_approval', 'applied', 'rejected')",
            name="ck_improvement_proposals_status",
        ),
    )

    op.create_table(
        "schedules",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_schedules_user_id_users"),
        ),
        sa.Column("cron", sa.Text()),
        sa.Column("run_at", sa.DateTime(timezone=True)),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true")),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "secrets",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_secrets_user_id_users"),
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("user_id", "name", name="uq_secrets_user_name"),
    )

    op.create_table(
        "outbox",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("channel", sa.Text()),
        sa.Column("chat_id", sa.Text()),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("dedupe_key", sa.Text()),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0")),
        sa.Column("next_try_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("dedupe_key", name="uq_outbox_dedupe_key"),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'failed', 'dead')", name="ck_outbox_status"
        ),
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("actor", sa.Text()),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text()),
        sa.Column("details", postgresql.JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    # ── Indexes (PROJECT_PLAN.md 6.4) ──────────────────────────────────────
    op.create_index("ix_events_status_received_at", "events", ["status", "received_at"])
    op.create_index("ix_approvals_status_expires_at", "approvals", ["status", "expires_at"])
    op.create_index("ix_memories_user_type", "memories", ["user_id", "type"])
    op.create_index("ix_outbox_status_next_try_at", "outbox", ["status", "next_try_at"])
    op.create_index("ix_schedules_enabled_next_run_at", "schedules", ["enabled", "next_run_at"])

    # Descending / partial / vector indexes require raw SQL.
    op.execute(
        "CREATE INDEX ix_tasks_user_status_created ON tasks (user_id, status, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_tasks_status_active ON tasks (status) "
        "WHERE status IN ('running', 'waiting_approval')"
    )
    op.execute(
        "CREATE INDEX ix_memories_embedding_hnsw ON memories "
        "USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX ix_skills_embedding_hnsw ON skills USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute("CREATE INDEX ix_audit_logs_created_at ON audit_logs (created_at DESC)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_audit_logs_created_at")
    op.execute("DROP INDEX IF EXISTS ix_skills_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_memories_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_tasks_status_active")
    op.execute("DROP INDEX IF EXISTS ix_tasks_user_status_created")

    op.drop_index("ix_schedules_enabled_next_run_at", table_name="schedules")
    op.drop_index("ix_outbox_status_next_try_at", table_name="outbox")
    op.drop_index("ix_memories_user_type", table_name="memories")
    op.drop_index("ix_approvals_status_expires_at", table_name="approvals")
    op.drop_index("ix_events_status_received_at", table_name="events")

    op.drop_table("audit_logs")
    op.drop_table("outbox")
    op.drop_table("secrets")
    op.drop_table("schedules")
    op.drop_table("improvement_proposals")
    op.drop_table("reflections")
    op.drop_table("demo_events")
    op.drop_table("demonstrations")
    op.drop_table("skill_runs")
    op.drop_table("skill_versions")
    op.drop_table("skills")
    op.drop_table("memories")
    op.drop_table("approvals")
    op.drop_table("tool_calls")
    op.drop_table("task_steps")
    op.drop_table("tasks")
    op.drop_table("events")
    op.drop_table("channel_identities")
    op.drop_table("users")

    # The `vector` extension is intentionally left installed.
