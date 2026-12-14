"""Persist the health of the derived memory and its retry schedule."""

import sqlalchemy as sa

from alembic import op

revision = "f1e2d3c4b5a6"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_refresh_state",
        sa.Column("user_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("last_success_at", sa.Text()),
        sa.Column("last_attempt_at", sa.Text()),
        sa.Column("last_status", sa.Text(), nullable=False, server_default="ok"),
        sa.Column("last_error", sa.Text()),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_after", sa.Text()),
    )


def downgrade() -> None:
    op.drop_table("memory_refresh_state")
