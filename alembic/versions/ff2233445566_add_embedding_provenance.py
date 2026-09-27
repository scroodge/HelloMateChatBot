"""add embedding provenance to conversation_message_embeddings

Revision ID: ff2233445566
Revises: ee11223344ff
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "ff2233445566"
down_revision = "ee11223344ff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_message_embeddings") as batch_op:
        batch_op.add_column(sa.Column("embedding_model", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("embedding_dim", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("conversation_message_embeddings") as batch_op:
        batch_op.drop_column("embedding_dim")
        batch_op.drop_column("embedding_model")
