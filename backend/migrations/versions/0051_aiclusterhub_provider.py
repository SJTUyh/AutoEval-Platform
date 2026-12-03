"""AiClusterHub 对接层透传身份的用户来源。"""

import sqlalchemy as sa
from alembic import op

revision = "0051_aiclusterhub_provider"
down_revision = "0050_report_execution_round"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_platform_user_provider", "platform_user", type_="check")
    op.create_check_constraint(
        "ck_platform_user_provider",
        "platform_user",
        "provider IN ('github','gitcode','password','aiclusterhub')",
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM platform_user WHERE provider = 'aiclusterhub')")
    ):
        raise RuntimeError("已有 AiClusterHub 接入用户，回退前请先迁移这些账号。")
    op.drop_constraint("ck_platform_user_provider", "platform_user", type_="check")
    op.create_check_constraint(
        "ck_platform_user_provider", "platform_user", "provider IN ('github','gitcode','password')"
    )
