"""add assistant task runs

Revision ID: 16dbf43cff97
Revises: ff2233445566
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "16dbf43cff97"
down_revision = "ff2233445566"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_task_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("due_at", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("completed_at", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("idx_assistant_task_runs_task", "assistant_task_runs", ["task_id"])
    op.create_index(
        "idx_assistant_task_runs_owner_created",
        "assistant_task_runs",
        ["owner_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_assistant_task_runs_owner_created", table_name="assistant_task_runs")
    op.drop_index("idx_assistant_task_runs_task", table_name="assistant_task_runs")
    op.drop_table("assistant_task_runs")
