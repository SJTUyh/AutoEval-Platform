"""Append-only recovered result evidence. Historical cases/reports are unchanged."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0036_result_revisions"
down_revision = "0035_budget_requests"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "result_archive_revision",
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("evaluation_run.id"), nullable=False),
        sa.Column("dataset_key", sa.String(128), nullable=False),
        sa.Column(
            "parent_collection_id",
            UUID(as_uuid=True),
            sa.ForeignKey("unified_result_collection.id"),
            nullable=False,
        ),
        sa.Column("object_key", sa.String(256), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("provenance", JSONB(), nullable=False),
        sa.Column("summary", JSONB(), nullable=False),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("run_id", "dataset_key", "sha256"),
    )


def downgrade():
    op.drop_table("result_archive_revision")
