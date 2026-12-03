"""合并 AiClusterHub 用户来源与资源预检迁移。"""

revision = "0053_merge_hub_preflight"
down_revision = ("0052_preflight_slots", "0051_aiclusterhub_provider")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
