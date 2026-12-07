"""Persist follow-up execution rounds, requests and shards."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0040_execution_rounds"
down_revision = "0039_merge_report_and_execution"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "evaluation_execution_round",
        sa.Column(
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("evaluation_run.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("source_number", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("scope_sha256", sa.String(64), nullable=False),
        sa.Column("selection", JSONB(), nullable=False),
        sa.Column("state", sa.String(24), server_default="queued", nullable=False),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("run_id", "number"),
        sa.UniqueConstraint("run_id", "source_number"),
        sa.CheckConstraint("source_number >= 1 AND number = source_number + 1"),
        sa.CheckConstraint("operation IN ('resume', 'case_retry')"),
    )
    op.create_table(
        "evaluation_round_request",
        sa.Column("run_id", UUID(as_uuid=True), sa.ForeignKey("evaluation_run.id"), nullable=False),
        sa.Column(
            "round_id",
            UUID(as_uuid=True),
            sa.ForeignKey("evaluation_execution_round.id"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(256), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("run_id", "idempotency_key"),
    )
    op.create_table(
        "evaluation_execution_shard",
        sa.Column(
            "round_id",
            UUID(as_uuid=True),
            sa.ForeignKey("evaluation_execution_round.id"),
            nullable=False,
        ),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("state", sa.String(24), server_default="pending", nullable=False),
        sa.Column("summary", JSONB()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("round_id", "position"),
        sa.CheckConstraint("position >= 0"),
    )
    op.create_table(
        "execution_shard_environment",
        sa.Column(
            "shard_id",
            UUID(as_uuid=True),
            sa.ForeignKey("evaluation_execution_shard.id"),
            primary_key=True,
        ),
        sa.Column(
            "resource_id",
            UUID(as_uuid=True),
            sa.ForeignKey("ssh_resource_binding.id"),
            nullable=False,
        ),
        sa.Column("template", JSONB(), nullable=False),
        sa.Column("container_id", sa.String(64)),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("cleanup_attempted_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_execution_shard_environment_state", "execution_shard_environment", ["state"]
    )


def downgrade():
    op.drop_table("execution_shard_environment")
    op.drop_table("evaluation_execution_shard")
    op.drop_table("evaluation_round_request")
    op.drop_table("evaluation_execution_round")
