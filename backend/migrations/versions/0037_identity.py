"""OAuth identity: platform users, one-time authorize states and server-side sessions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0037_identity"
down_revision = "0036_result_revisions"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "platform_user",
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_uid", sa.String(64), nullable=False),
        sa.Column("login", sa.String(128), nullable=False),
        sa.Column("display_name", sa.String(256), nullable=False),
        sa.Column("email", sa.String(256)),
        sa.Column("avatar_url", sa.String(512)),
        sa.Column("role", sa.String(16), server_default="regular", nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("provider", "provider_uid", name="uq_platform_user_provider_uid"),
        sa.CheckConstraint("provider IN ('github','gitcode')", name="ck_platform_user_provider"),
        sa.CheckConstraint("role IN ('admin','regular')", name="ck_platform_user_role"),
    )
    op.create_table(
        "oauth_state",
        sa.Column("token", sa.String(96), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("provider IN ('github','gitcode')", name="ck_oauth_state_provider"),
    )
    op.create_table(
        "user_session",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("platform_user.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade():
    op.drop_table("user_session")
    op.drop_table("oauth_state")
    op.drop_table("platform_user")
