"""Keep gift analysis signals so a re-run reads only new messages."""

import sqlalchemy as sa

from alembic import op

revision = "e7f8a9b0c1d2"
down_revision = "b7c1d2e3f4a5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("gift_analyses") as batch:
        batch.add_column(sa.Column("signals", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column("signals_max_id", sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    with op.batch_alter_table("gift_analyses") as batch:
        batch.drop_column("signals_max_id")
        batch.drop_column("signals")
