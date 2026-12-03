"""Coordinate isolated environment checks across planning workers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0052_preflight_slots"
down_revision = "0051_job_retry"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("planning_job", sa.Column("started_at", sa.DateTime(timezone=True)))
    op.create_table(
        "preflight_worker_heartbeat",
        sa.Column("worker_id", sa.String(128), primary_key=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "preflight_slot",
        sa.Column("owner_id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "job_id",
            UUID(as_uuid=True),
            sa.ForeignKey("planning_job.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("task_id", sa.String(256), nullable=False),
        sa.Column("host_fingerprint", sa.String(64), nullable=False),
        sa.Column("cache_key", sa.String(64), nullable=False),
        sa.Column("outcome", JSONB()),
        sa.Column("occupied", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_preflight_slot_host", "preflight_slot", ["host_fingerprint", "occupied"])
    op.create_index("ix_preflight_slot_job", "preflight_slot", ["job_id"])
    op.create_index(
        "uq_preflight_slot_active_check",
        "preflight_slot",
        ["cache_key"],
        unique=True,
        postgresql_where=sa.text("occupied"),
    )


def downgrade():
    active = op.get_bind().scalar(sa.text("SELECT 1 FROM preflight_slot WHERE occupied LIMIT 1"))
    if active:
        raise RuntimeError("Drain or reconcile occupied preflight slots before downgrade")
    op.drop_table("preflight_slot")
    op.drop_table("preflight_worker_heartbeat")
    op.drop_column("planning_job", "started_at")
