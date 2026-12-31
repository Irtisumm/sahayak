"""Persist provider pricing model and fixed-subscription limits.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-24

Existing provider rows retain token pricing semantics. Per-token prices remain
nullable so fixed-subscription providers do not need synthetic token rates.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "provider_configs",
        sa.Column("pricing_model", sa.Text(), server_default="token", nullable=False),
    )
    op.add_column("provider_configs", sa.Column("fixed_cost_usd", sa.Float(), nullable=True))
    op.add_column(
        "provider_configs", sa.Column("included_input_tokens", sa.Integer(), nullable=True)
    )
    op.add_column(
        "provider_configs", sa.Column("included_output_tokens", sa.Integer(), nullable=True)
    )
    with op.batch_alter_table("provider_configs") as batch_op:
        batch_op.create_check_constraint(
            "ck_provider_configs_pricing_model",
            "pricing_model IN ('token', 'fixed_subscription')",
        )
        batch_op.create_check_constraint(
            "ck_provider_configs_pricing_terms",
            "(pricing_model = 'token' AND fixed_cost_usd IS NULL "
            "AND included_input_tokens IS NULL AND included_output_tokens IS NULL) OR "
            "(pricing_model = 'fixed_subscription' AND price_input_per_million IS NULL "
            "AND price_output_per_million IS NULL AND fixed_cost_usd IS NOT NULL "
            "AND fixed_cost_usd > 0 AND included_input_tokens IS NOT NULL "
            "AND included_input_tokens >= 0 AND included_output_tokens IS NOT NULL "
            "AND included_output_tokens >= 1)",
        )


def downgrade() -> None:
    with op.batch_alter_table("provider_configs") as batch_op:
        batch_op.drop_constraint("ck_provider_configs_pricing_terms", type_="check")
        batch_op.drop_constraint("ck_provider_configs_pricing_model", type_="check")
    op.drop_column("provider_configs", "included_output_tokens")
    op.drop_column("provider_configs", "included_input_tokens")
    op.drop_column("provider_configs", "fixed_cost_usd")
    op.drop_column("provider_configs", "pricing_model")
