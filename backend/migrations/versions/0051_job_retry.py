"""Enable historical job replay."""

import sqlalchemy as sa
from alembic import op

revision = "0051_job_retry"
down_revision = "0050_report_execution_round"
branch_labels = None
depends_on = None
TABLE = "evaluation_execution_round"


def upgrade():
    for table in ("dataset_execution", "evaluation_execution_shard"):
        columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for name in ("launch_sha256", "workspace_sha256"):
            if name not in columns:
                op.add_column(table, sa.Column(name, sa.String(64)))
    checks = sa.inspect(op.get_bind()).get_check_constraints(TABLE)
    (old,) = [c["name"] for c in checks if "case_retry" in c["sqltext"]]
    op.drop_constraint(old, TABLE, type_="check")
    op.create_check_constraint(
        "ck_round_operation", TABLE, "operation IN ('resume', 'case_retry', 'job_retry')"
    )


def downgrade():
    for table in ("dataset_execution", "evaluation_execution_shard"):
        op.drop_column(table, "workspace_sha256")
        op.drop_column(table, "launch_sha256")
    op.drop_constraint("ck_round_operation", TABLE, type_="check")
    op.create_check_constraint("ck_round_operation", TABLE, "operation IN ('resume', 'case_retry')")
