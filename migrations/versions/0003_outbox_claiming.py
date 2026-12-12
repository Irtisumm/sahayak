"""add outbox claiming (status 'sending' + locked_until)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-12

Postgres-only (the SQLite LITE MODE path uses ``Base.metadata.create_all`` and
never runs this migration). Extends the outbox CHECK constraint to allow the
``sending`` in-flight status and adds a ``locked_until`` timestamp so
dispatchers can atomically claim a row with a conditional UPDATE.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Rebuild the outbox status CHECK to include the new 'sending' state.
    op.execute("ALTER TABLE outbox DROP CONSTRAINT ck_outbox_status")
    op.execute(
        "ALTER TABLE outbox ADD CONSTRAINT ck_outbox_status "
        "CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'dead'))"
    )
    op.execute("ALTER TABLE outbox ADD COLUMN locked_until TIMESTAMPTZ NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE outbox DROP COLUMN locked_until")
    op.execute("ALTER TABLE outbox DROP CONSTRAINT ck_outbox_status")
    op.execute(
        "ALTER TABLE outbox ADD CONSTRAINT ck_outbox_status "
        "CHECK (status IN ('pending', 'sent', 'failed', 'dead'))"
    )
