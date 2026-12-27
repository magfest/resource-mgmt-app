"""Add the pick history table for fixes made on the Picking page.

Revision ID: ph8v2k6n4q1d
Revises: pk3t7w9r2m5c
"""
import sqlalchemy as sa
from alembic import op

revision = "ph8v2k6n4q1d"
down_revision = "pk3t7w9r2m5c"
branch_labels = None
depends_on = None


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _big():
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade():
    if _has_table("inv_pick_events"):
        return
    op.create_table(
        "inv_pick_events",
        sa.Column("id", _big(), primary_key=True),
        sa.Column("pick_id", _big(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("summary", sa.String(255), nullable=False),
        sa.Column("performed_by_user_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["pick_id"], ["inv_picks.id"],
                                name="fk_inv_pick_events_pick_id"),
    )
    op.create_index("ix_inv_pick_events_pick_id", "inv_pick_events", ["pick_id"])


def downgrade():
    if _has_table("inv_pick_events"):
        op.drop_table("inv_pick_events")
