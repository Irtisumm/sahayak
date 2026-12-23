"""Add durable provider and integration capability metadata tables.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23

Credential material is never stored here; configs contain nullable references to
rows in ``secrets`` only. History stores safe metadata snapshots.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_configs",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("provider_type", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("auth_method", sa.Text(), nullable=False),
        sa.Column("secret_id", sa.Text(), sa.ForeignKey("secrets.id", ondelete="SET NULL")),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("context_window_tokens", sa.Integer(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Float(), nullable=False),
        sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("price_input_per_million", sa.Float()),
        sa.Column("price_output_per_million", sa.Float()),
        sa.Column("price_currency", sa.Text(), nullable=False),
        sa.Column("price_verified", sa.Boolean(), nullable=False),
        sa.Column("price_reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("lifecycle_state", sa.Text(), nullable=False),
        sa.Column("fallback_order", sa.Integer()),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("validation_status", sa.Text(), nullable=False),
        sa.Column("validated_at", sa.DateTime(timezone=True)),
        sa.Column("validation_result", sa.JSON()),
        sa.Column("health_status", sa.Text(), nullable=False),
        sa.Column("health_checked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "owner_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("name", name="uq_provider_configs_name"),
        sa.CheckConstraint(
            "provider_type IN ('llm', 'embedding', 'image', 'audio', 'rerank', 'other', 'custom')",
            name="ck_provider_configs_provider_type",
        ),
        sa.CheckConstraint(
            "auth_method IN ('none', 'secret_ref')",
            name="ck_provider_configs_auth_method",
        ),
        sa.CheckConstraint(
            "lifecycle_state IN ('registered', 'pending_validation', 'validated', 'active', "
            "'fallback', 'disabled', 'unhealthy', 'revoked')",
            name="ck_provider_configs_lifecycle_state",
        ),
        sa.CheckConstraint(
            "validation_status IN ('unvalidated', 'valid', 'invalid', 'error')",
            name="ck_provider_configs_validation_status",
        ),
        sa.CheckConstraint("context_window_tokens > 0", name="ck_provider_configs_context_window"),
        sa.CheckConstraint("max_output_tokens > 0", name="ck_provider_configs_max_output"),
        sa.CheckConstraint(
            "max_output_tokens <= context_window_tokens",
            name="ck_provider_configs_output_within_context",
        ),
        sa.CheckConstraint("timeout_seconds > 0", name="ck_provider_configs_timeout"),
        sa.CheckConstraint("max_concurrency > 0", name="ck_provider_configs_concurrency"),
        sa.CheckConstraint(
            "fallback_order IS NULL OR fallback_order >= 0",
            name="ck_provider_configs_fallback_order",
        ),
        sa.CheckConstraint("config_version > 0", name="ck_provider_configs_version"),
        sa.CheckConstraint(
            "price_input_per_million IS NULL OR price_input_per_million >= 0",
            name="ck_provider_configs_price_input",
        ),
        sa.CheckConstraint(
            "price_output_per_million IS NULL OR price_output_per_million >= 0",
            name="ck_provider_configs_price_output",
        ),
        sa.CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unhealthy')",
            name="ck_provider_configs_health_status",
        ),
    )
    op.create_index(
        "ix_provider_configs_status_owner", "provider_configs", ["lifecycle_state", "owner_id"]
    )
    op.create_index(
        "uq_provider_configs_one_active_per_owner",
        "provider_configs",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("lifecycle_state = 'active'"),
        sqlite_where=sa.text("lifecycle_state = 'active'"),
    )

    op.create_table(
        "provider_config_history",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "provider_config_id",
            sa.Uuid(),
            sa.ForeignKey("provider_configs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("safe_metadata", sa.JSON(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id")),
        sa.Column("approval_id", sa.Text(), sa.ForeignKey("approvals.id")),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "provider_config_id", "config_version", name="uq_provider_config_history_version"
        ),
        sa.CheckConstraint("config_version > 0", name="ck_provider_config_history_version"),
    )
    op.create_index(
        "ix_provider_config_history_config_created",
        "provider_config_history",
        ["provider_config_id", "created_at"],
    )

    op.create_table(
        "integration_configs",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("integration_type", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text()),
        sa.Column(
            "provider_config_id",
            sa.Uuid(),
            sa.ForeignKey("provider_configs.id", ondelete="SET NULL"),
        ),
        sa.Column("base_url", sa.Text()),
        sa.Column("namespace", sa.Text()),
        sa.Column("allowed_tools", sa.JSON(), nullable=False),
        sa.Column("max_request_bytes", sa.Integer()),
        sa.Column("max_response_bytes", sa.Integer()),
        sa.Column("auth_method", sa.Text(), nullable=False),
        sa.Column("secret_id", sa.Text(), sa.ForeignKey("secrets.id", ondelete="SET NULL")),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("selected_operations", sa.JSON(), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("approval_required", sa.Boolean(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("lifecycle_state", sa.Text(), nullable=False),
        sa.Column("approved_hash", sa.Text()),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("fallback_order", sa.Integer()),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("validation_status", sa.Text(), nullable=False),
        sa.Column("validated_at", sa.DateTime(timezone=True)),
        sa.Column("validation_result", sa.JSON()),
        sa.Column("health_status", sa.Text(), nullable=False),
        sa.Column("health_checked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "owner_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("name", name="uq_integration_configs_name"),
        sa.CheckConstraint(
            "integration_type IN ('api', 'mcp', 'cloud', 'browser', 'storage', 'messaging', 'other')",
            name="ck_integration_configs_type",
        ),
        sa.CheckConstraint(
            "auth_method IN ('none', 'secret_ref')",
            name="ck_integration_configs_auth_method",
        ),
        sa.CheckConstraint(
            "lifecycle_state IN ('inactive', 'active', 'disabled', 'revoked')",
            name="ck_integration_configs_lifecycle_state",
        ),
        sa.CheckConstraint(
            "validation_status IN ('unvalidated', 'valid', 'invalid', 'error')",
            name="ck_integration_configs_validation_status",
        ),
        sa.CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unhealthy')",
            name="ck_integration_configs_health_status",
        ),
        sa.CheckConstraint("timeout_seconds > 0", name="ck_integration_configs_timeout"),
        sa.CheckConstraint("max_concurrency > 0", name="ck_integration_configs_concurrency"),
        sa.CheckConstraint(
            "max_request_bytes IS NULL OR max_request_bytes > 0",
            name="ck_integration_configs_request_bytes",
        ),
        sa.CheckConstraint(
            "max_response_bytes IS NULL OR max_response_bytes > 0",
            name="ck_integration_configs_response_bytes",
        ),
        sa.CheckConstraint(
            "fallback_order IS NULL OR fallback_order >= 0",
            name="ck_integration_configs_fallback_order",
        ),
        sa.CheckConstraint("config_version > 0", name="ck_integration_configs_version"),
    )
    op.create_index(
        "ix_integration_configs_status_owner",
        "integration_configs",
        ["lifecycle_state", "owner_id"],
    )

    op.create_table(
        "integration_usage_windows",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "integration_id",
            sa.Uuid(),
            sa.ForeignKey("integration_configs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_requests", sa.Integer(), nullable=False),
        sa.Column("request_limit", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "integration_id", "window_start", name="uq_integration_usage_window_start"
        ),
        sa.CheckConstraint("used_requests >= 0", name="ck_integration_usage_used_nonnegative"),
        sa.CheckConstraint("request_limit > 0", name="ck_integration_usage_limit_positive"),
        sa.CheckConstraint(
            "used_requests <= request_limit", name="ck_integration_usage_within_limit"
        ),
    )
    op.create_index(
        "ix_integration_usage_window_lookup",
        "integration_usage_windows",
        ["integration_id", "window_start"],
    )

    op.create_table(
        "integration_config_history",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "integration_config_id",
            sa.Uuid(),
            sa.ForeignKey("integration_configs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("safe_metadata", sa.JSON(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id")),
        sa.Column("approval_id", sa.Text(), sa.ForeignKey("approvals.id")),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "integration_config_id", "config_version", name="uq_integration_config_history_version"
        ),
        sa.CheckConstraint("config_version > 0", name="ck_integration_config_history_version"),
    )
    op.create_index(
        "ix_integration_config_history_config_created",
        "integration_config_history",
        ["integration_config_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_integration_config_history_config_created", table_name="integration_config_history"
    )
    op.drop_table("integration_config_history")
    op.drop_index("ix_integration_usage_window_lookup", table_name="integration_usage_windows")
    op.drop_table("integration_usage_windows")
    op.drop_index("ix_integration_configs_status_owner", table_name="integration_configs")
    op.drop_table("integration_configs")
    op.drop_index("ix_provider_config_history_config_created", table_name="provider_config_history")
    op.drop_table("provider_config_history")
    op.drop_index("uq_provider_configs_one_active_per_owner", table_name="provider_configs")
    op.drop_index("ix_provider_configs_status_owner", table_name="provider_configs")
    op.drop_table("provider_configs")
