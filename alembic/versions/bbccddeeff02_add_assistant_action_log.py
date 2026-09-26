"""add assistant action log

Revision ID: bbccddeeff02
Revises: aabbccddeef1
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "bbccddeeff02"
down_revision = "aabbccddeef1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_action_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Integer()),
        sa.Column("action_type", sa.Text(), nullable=False),
        sa.Column("payload", sa.Text()),
        sa.Column("rationale", sa.Text()),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index(
        "idx_assistant_action_log_owner_created",
        "assistant_action_log",
        ["owner_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_assistant_action_log_owner_created", table_name="assistant_action_log")
    op.drop_table("assistant_action_log")
