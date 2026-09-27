"""add assistant directives

Revision ID: ee11223344ff
Revises: dd0011223344
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "ee11223344ff"
down_revision = "dd0011223344"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_directives",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )
    op.create_index(
        "idx_assistant_directives_owner_profile",
        "assistant_directives",
        ["owner_id", "profile_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_assistant_directives_owner_profile", table_name="assistant_directives")
    op.drop_table("assistant_directives")
