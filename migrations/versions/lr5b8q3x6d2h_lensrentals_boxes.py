"""Add LensRentals orders and their boxes.

Revision ID: lr5b8q3x6d2h
Revises: rn4k7t2w9c5p
"""
import sqlalchemy as sa
from alembic import op

revision = "lr5b8q3x6d2h"
down_revision = "rn4k7t2w9c5p"
branch_labels = None
depends_on = None


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade():
    if not _has_table("inv_lr_orders"):
        op.create_table(
            "inv_lr_orders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("event_cycle_id", sa.Integer(),
                      sa.ForeignKey("event_cycles.id", name="fk_inv_lr_orders_event_cycle_id"),
                      nullable=False),
            sa.Column("department_id", sa.Integer(),
                      sa.ForeignKey("departments.id", name="fk_inv_lr_orders_department_id"),
                      nullable=False),
            sa.Column("order_number", sa.String(32), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("uploaded_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("created_by_user_id", sa.String(64), nullable=True),
            sa.UniqueConstraint("order_number", name="uq_inv_lr_orders_order_number"),
        )
        op.create_index("ix_inv_lr_orders_event_cycle_id", "inv_lr_orders", ["event_cycle_id"])
        op.create_index("ix_inv_lr_orders_department_id", "inv_lr_orders", ["department_id"])
    if not _has_table("inv_lr_boxes"):
        op.create_table(
            "inv_lr_boxes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_id", sa.Integer(),
                      sa.ForeignKey("inv_lr_orders.id", name="fk_inv_lr_boxes_order_id"),
                      nullable=False),
            sa.Column("box_number", sa.Integer(), nullable=False),
            sa.Column("size", sa.String(32), nullable=True),
            sa.Column("carrier", sa.String(32), nullable=True),
            sa.Column("tracking", sa.String(64), nullable=False),
            sa.Column("contents_json", sa.Text(), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("off_page", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("received_at", sa.DateTime(), nullable=True),
            sa.Column("received_by_user_id", sa.String(64), nullable=True),
            sa.Column("received_shift_id", sa.Integer(),
                      sa.ForeignKey("inv_shifts.id", name="fk_inv_lr_boxes_received_shift_id"),
                      nullable=True),
            sa.UniqueConstraint("tracking", name="uq_inv_lr_boxes_tracking"),
        )
        op.create_index("ix_inv_lr_boxes_order_id", "inv_lr_boxes", ["order_id"])


def downgrade():
    if _has_table("inv_lr_boxes"):
        op.drop_table("inv_lr_boxes")
    if _has_table("inv_lr_orders"):
        op.drop_table("inv_lr_orders")
