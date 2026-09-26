"""add assistant tasks

Revision ID: aabbccddeef1
Revises: 99aabbccdde0
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "aabbccddeef1"
down_revision = "99aabbccdde0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer()),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text()),
        sa.Column("origin_ref", sa.Text()),
        sa.Column("due_at", sa.Text()),
        sa.Column("recurrence", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("next_check_at", sa.Text()),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer()),
        sa.Column("failure_count", sa.Integer(), nullable=False),
        sa.Column("last_notified_at", sa.Text()),
        sa.Column("gave_up_at", sa.Text()),
        sa.Column("lease_until", sa.Text()),
        sa.Column("lease_token", sa.Text()),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("completed_at", sa.Text()),
    )
    op.create_index(
        "idx_assistant_tasks_owner_status_check",
        "assistant_tasks",
        ["owner_id", "status", "next_check_at"],
    )
    op.create_index("idx_assistant_tasks_owner_due", "assistant_tasks", ["owner_id", "due_at"])


def downgrade() -> None:
    op.drop_index("idx_assistant_tasks_owner_due", table_name="assistant_tasks")
    op.drop_index("idx_assistant_tasks_owner_status_check", table_name="assistant_tasks")
    op.drop_table("assistant_tasks")
