"""add assistant memories

Revision ID: ccddeeff0003
Revises: bbccddeeff02
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "ccddeeff0003"
down_revision = "bbccddeeff02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_memories",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer()),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("category", sa.Text()),
        sa.Column("permanence", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("recall_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("last_recalled_at", sa.Text()),
        sa.Column("retired_at", sa.Text()),
        sa.Column("embedding", sa.LargeBinary()),
        sa.Column("embedding_model", sa.Text()),
        sa.Column("embedding_dim", sa.Integer()),
    )
    op.create_index(
        "idx_assistant_memories_owner_retired", "assistant_memories", ["owner_id", "retired_at"]
    )
    op.create_index(
        "idx_assistant_memories_owner_category", "assistant_memories", ["owner_id", "category"]
    )


def downgrade() -> None:
    op.drop_index("idx_assistant_memories_owner_category", table_name="assistant_memories")
    op.drop_index("idx_assistant_memories_owner_retired", table_name="assistant_memories")
    op.drop_table("assistant_memories")
