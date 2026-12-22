"""tasks.status gains 'awaiting_input' (owner-input clarification gate)

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-22

A clean worker run that ends by asking the owner clarifying questions is now
recorded as ``awaiting_input`` instead of ``failed`` (production incident
2026-12-22, task-a3fd7b5158a900bd). Existing rows are untouched: no live task
ever held that outcome before, so the widening is purely additive to the
CHECK constraint.

Postgres-targeted like 0006-0009 (the SQLite LITE path widens the same
CHECK in place via apps.run_lite._ensure_lite_schema, because create_all
never ALTERs existing tables). NOT applied to the live SQLite production
database by alembic.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_STATUS_CHECK = (
    "status IN ('queued', 'planning', 'running', 'waiting_approval', "
    "'verifying', 'succeeded', 'failed', 'cancelled')"
)
_NEW_STATUS_CHECK = (
    "status IN ('queued', 'planning', 'running', 'waiting_approval', "
    "'verifying', 'succeeded', 'failed', 'cancelled', 'awaiting_input')"
)


def upgrade() -> None:
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.drop_constraint("ck_tasks_status", type_="check")
        batch_op.create_check_constraint("ck_tasks_status", _NEW_STATUS_CHECK)


def downgrade() -> None:
    # Only safe while no row holds 'awaiting_input'; those tasks would need a
    # terminal state first. Guarded by the constraint swap failing closed.
    op.execute(
        "UPDATE tasks SET status = 'failed',"
        " error = json_build_object('code', 'task_failed',"
        " 'detail', 'downgraded_from_awaiting_input')"
        " WHERE status = 'awaiting_input'"
    )
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.drop_constraint("ck_tasks_status", type_="check")
        batch_op.create_check_constraint("ck_tasks_status", _OLD_STATUS_CHECK)
