"""Separate discovery from explicit approval of contact processing."""

import sqlalchemy as sa

from alembic import op

revision = "2ab6e7dc9f01"
down_revision = "16dbf43cff97"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contact_access",
        sa.Column("user_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("display_name", sa.Text()),
        sa.Column("source", sa.Text()),
        sa.Column("discovered_at", sa.Text()),
        sa.Column("approval_id", sa.Text()),
        sa.Column("approved_by", sa.BigInteger()),
    )
    op.execute(
        """
        INSERT INTO contact_access (user_id, display_name)
        SELECT existing.user_id, p.display_name FROM (
            SELECT user_id FROM user_profiles
            UNION SELECT user_id FROM user_settings
            UNION SELECT contact_user_id FROM business_chats
            UNION SELECT user_id FROM conversation_messages
        ) AS existing LEFT JOIN user_profiles AS p ON p.user_id = existing.user_id
        WHERE existing.user_id > 0
    """
    )


def downgrade() -> None:
    op.drop_table("contact_access")
