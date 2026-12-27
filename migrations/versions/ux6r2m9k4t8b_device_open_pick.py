"""Remember the Pick station's open order on each scanner.

Revision ID: ux6r2m9k4t8b
Revises: ux3b8n5q1w7d
"""
import sqlalchemy as sa
from alembic import op

revision = "ux6r2m9k4t8b"
down_revision = "ux3b8n5q1w7d"
branch_labels = None
depends_on = None

_PICK_FK = "fk_inv_devices_pick_id"
_TOTE_FK = "fk_inv_devices_pick_tote_id"


def _columns():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("inv_devices")}


def _bigint():
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade():
    if "pick_id" in _columns():
        return
    with op.batch_alter_table("inv_devices") as batch:
        batch.add_column(sa.Column("pick_id", _bigint(), nullable=True))
        batch.add_column(sa.Column("pick_tote_id", _bigint(), nullable=True))
        batch.add_column(sa.Column("pick_user_id", sa.String(64), nullable=True))
        batch.create_foreign_key(_PICK_FK, "inv_picks", ["pick_id"], ["id"],
                                 ondelete="SET NULL")
        batch.create_foreign_key(_TOTE_FK, "inv_pick_totes", ["pick_tote_id"], ["id"],
                                 ondelete="SET NULL")


def downgrade():
    if "pick_id" not in _columns():
        return
    with op.batch_alter_table("inv_devices") as batch:
        batch.drop_constraint(_TOTE_FK, type_="foreignkey")
        batch.drop_constraint(_PICK_FK, type_="foreignkey")
        batch.drop_column("pick_user_id")
        batch.drop_column("pick_tote_id")
        batch.drop_column("pick_id")
