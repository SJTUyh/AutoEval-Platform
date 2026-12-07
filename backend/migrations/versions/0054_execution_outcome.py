"""保存各版本报告对应的执行结论。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0054_execution_outcome"
down_revision = "0053_merge_hub_preflight"
branch_labels = depends_on = None


def upgrade():
    op.add_column("evaluation_report", sa.Column("execution_outcome", JSONB(), nullable=True))


def downgrade():
    op.drop_column("evaluation_report", "execution_outcome")
