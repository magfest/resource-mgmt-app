"""Add the placeholder flag to Supply items.

Revision ID: ux3b8n5q1w7d
Revises: ph8v2k6n4q1d
"""
import sqlalchemy as sa
from alembic import op

revision = "ux3b8n5q1w7d"
down_revision = "ph8v2k6n4q1d"
branch_labels = None
depends_on = None


def _has_column(table, column):
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    if _has_column("supply_items", "is_placeholder"):
        return
    with op.batch_alter_table("supply_items") as batch:
        batch.add_column(sa.Column("is_placeholder", sa.Boolean(), nullable=False,
                                   server_default=sa.false()))


def downgrade():
    if not _has_column("supply_items", "is_placeholder"):
        return
    with op.batch_alter_table("supply_items") as batch:
        batch.drop_column("is_placeholder")
