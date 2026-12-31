"""Add a credential-free provider selection snapshot to durable tasks.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-24

The nullable JSON snapshot pins non-secret provider identity and invocation
limits for an in-flight task. Credentials remain references and are resolved at
invocation time. Existing task rows are preserved unchanged.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("provider_selection", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "provider_selection")
