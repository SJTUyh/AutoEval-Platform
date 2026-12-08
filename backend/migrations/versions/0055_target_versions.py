"""Keep a stable public ID for versioned model services."""

import sqlalchemy as sa
from alembic import op

revision = "0055_target_versions"
down_revision = "0054_execution_outcome"
branch_labels = depends_on = None

TABLE = "target_binding_version"


def upgrade():
    # Each pre-existing ID remains independently addressable, including archived bindings.
    op.add_column(TABLE, sa.Column("service_id", sa.Uuid(), sa.ForeignKey(f"{TABLE}.id")))
    op.add_column(
        TABLE, sa.Column("superseded", sa.Boolean(), nullable=False, server_default="false")
    )
    op.create_index(
        "uq_target_current_successor",
        TABLE,
        ["service_id"],
        unique=True,
        postgresql_where=sa.text("NOT superseded"),
    )


def downgrade():
    op.drop_index("uq_target_current_successor", table_name=TABLE)
    op.drop_column(TABLE, "superseded")
    op.drop_column(TABLE, "service_id")
