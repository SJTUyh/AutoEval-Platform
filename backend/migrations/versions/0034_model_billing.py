"""Add official price versions and independent CNY budgets; no historical spend inferred."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0034_model_billing"
down_revision = "0033_langfuse_content_mode"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "model_price_version",
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("remote_model", sa.String(128), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("source_url", sa.String(2048), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rates", JSONB(), nullable=False),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("provider", "remote_model", "source_sha256"),
        sa.CheckConstraint("currency = 'CNY'"),
    )
    op.create_table(
        "model_budget_account",
        sa.Column("budget_key", sa.String(128), nullable=False, unique=True),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("total_limit", sa.Numeric(18, 6), nullable=False),
        sa.Column("evaluation_limit", sa.Numeric(18, 6), nullable=False),
        sa.Column("analysis_limit", sa.Numeric(18, 6), nullable=False),
        sa.Column("reserved", sa.Numeric(18, 6), nullable=False),
        sa.Column("spent", sa.Numeric(18, 6), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("policy", JSONB(), nullable=False),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("currency = 'CNY'"),
        sa.CheckConstraint("total_limit > 0 AND evaluation_limit >= 0 AND analysis_limit >= 0"),
        sa.CheckConstraint("evaluation_limit + analysis_limit <= total_limit"),
        sa.CheckConstraint("reserved >= 0 AND spent >= 0 AND reserved + spent <= total_limit"),
        sa.CheckConstraint("state IN ('configured','active','blocked','closed')"),
    )
    op.create_table(
        "target_billing_binding",
        sa.Column(
            "target_id",
            UUID(as_uuid=True),
            sa.ForeignKey("target_binding_version.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "price_id",
            UUID(as_uuid=True),
            sa.ForeignKey("model_price_version.id"),
            nullable=False,
        ),
        sa.Column(
            "budget_id",
            UUID(as_uuid=True),
            sa.ForeignKey("model_budget_account.id"),
            nullable=False,
        ),
        sa.Column("billing_basis", sa.String(32), nullable=False),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("billing_basis IN ('official_direct','official_reference')"),
    )


def downgrade():
    op.drop_table("target_billing_binding")
    op.drop_table("model_budget_account")
    op.drop_table("model_price_version")
