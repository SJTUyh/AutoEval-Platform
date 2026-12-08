"""Persist request reservations; no inferred release after interrupted model calls."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0035_budget_requests"
down_revision = "0034_model_billing"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "model_budget_request",
        sa.Column(
            "budget_id",
            UUID(as_uuid=True),
            sa.ForeignKey("model_budget_account.id"),
            nullable=False,
        ),
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("evaluation_run.id"), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("section", sa.String(16), nullable=False),
        sa.Column("dataset", sa.String(64), nullable=False),
        sa.Column("reserved_cost", sa.Numeric(18, 6), nullable=False),
        sa.Column("actual_cost", sa.Numeric(18, 6)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("usage", JSONB()),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("budget_id", "request_key"),
        sa.CheckConstraint("section IN ('evaluation','analysis')"),
        sa.CheckConstraint("state IN ('reserved','settled','unresolved')"),
        sa.CheckConstraint("reserved_cost > 0 AND (actual_cost IS NULL OR actual_cost >= 0)"),
    )


def downgrade():
    op.drop_table("model_budget_request")
