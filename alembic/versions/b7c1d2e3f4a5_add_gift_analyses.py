"""Add the per-contact gift analysis cache."""

import sqlalchemy as sa

from alembic import op

revision = "b7c1d2e3f4a5"
down_revision = "2ab6e7dc9f01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gift_analyses",
        sa.Column("user_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("result", sa.Text()),
        sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_message_max_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("gift_analyses")
