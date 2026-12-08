"""Platform configuration key-value store for admin-managed runtime settings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0046_platform_config"
down_revision = "0045_merge_identity_heads"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "platform_config",
        sa.Column("key", sa.String(64), nullable=False, unique=True),
        sa.Column("value", JSONB(), nullable=False),
        sa.Column("updated_by", sa.String(256), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade():
    op.drop_table("platform_config")
