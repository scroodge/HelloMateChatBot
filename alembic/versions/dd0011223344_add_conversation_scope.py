"""add conversation scope (WI-1.7 step 2)

Adds an explicit ``scope`` ("contact" | "assistant") to ``conversation_messages`` and
``conversation_message_embeddings``, backfilled from the sign of the existing ``user_id``
(assistant keys are always <= 0). Both operations are native SQLite ``ALTER TABLE`` statements
(a scalar default on a NOT NULL column, then a plain ``CREATE INDEX``), so the tables are not
recreated and their existing indexes are untouched.

Widening ``user_id`` to BigInteger (also done in ``schema.py``, for a future PostgreSQL move) is
not done here for existing databases: SQLite has no fixed-width integer type, so a column
declared INTEGER already stores any 64-bit value (this repository already relies on that:
assistant keys far outside int4 range are stored in this exact column today). Revisit before a
PostgreSQL move.

Revision ID: dd0011223344
Revises: ccddeeff0003
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "dd0011223344"
down_revision = "ccddeeff0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversation_messages") as batch_op:
        batch_op.add_column(sa.Column("scope", sa.Text(), nullable=False, server_default="contact"))
    op.execute("UPDATE conversation_messages SET scope = 'assistant' WHERE user_id <= 0")
    with op.batch_alter_table("conversation_messages") as batch_op:
        batch_op.create_index("idx_conversation_messages_scope_user", ["scope", "user_id"])

    with op.batch_alter_table("conversation_message_embeddings") as batch_op:
        batch_op.add_column(sa.Column("scope", sa.Text(), nullable=False, server_default="contact"))
    op.execute("UPDATE conversation_message_embeddings SET scope = 'assistant' WHERE user_id <= 0")
    with op.batch_alter_table("conversation_message_embeddings") as batch_op:
        batch_op.create_index("idx_message_embeddings_scope_user", ["scope", "user_id"])


def downgrade() -> None:
    with op.batch_alter_table("conversation_message_embeddings") as batch_op:
        batch_op.drop_index("idx_message_embeddings_scope_user")
        batch_op.drop_column("scope")
    with op.batch_alter_table("conversation_messages") as batch_op:
        batch_op.drop_index("idx_conversation_messages_scope_user")
        batch_op.drop_column("scope")
