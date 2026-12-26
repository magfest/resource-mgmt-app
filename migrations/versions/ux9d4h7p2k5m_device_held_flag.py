"""Hold a scanner flag sent after its shift timed out.

Revision ID: ux9d4h7p2k5m
Revises: ux6r2m9k4t8b
"""
import sqlalchemy as sa
from alembic import op

revision = "ux9d4h7p2k5m"
down_revision = "ux6r2m9k4t8b"
branch_labels = None
depends_on = None


def _has_column():
    return "held_flag" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("inv_devices")}


def upgrade():
    if _has_column():
        return
    with op.batch_alter_table("inv_devices") as batch:
        batch.add_column(sa.Column("held_flag", sa.JSON(), nullable=True))


def downgrade():
    if not _has_column():
        return
    with op.batch_alter_table("inv_devices") as batch:
        batch.drop_column("held_flag")
