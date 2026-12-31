"""Add rental orders and lines, and link rented assets to their line.

Revision ID: rn4k7t2w9c5p
Revises: lc8w3n5k2v7d
"""
import sqlalchemy as sa
from alembic import op

revision = "rn4k7t2w9c5p"
down_revision = "lc8w3n5k2v7d"
branch_labels = None
depends_on = None

OLD_TEXT = "A rented asset. Not in use yet."
NEW_TEXT = "A rented asset. One code per rental."
_UNIT_FK = "fk_inv_units_rental_line_id"
_UNIT_INDEX = "ix_inv_units_rental_line_id"


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _unit_columns():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("inv_units")}


def _describe_r(old, new):
    op.get_bind().execute(
        sa.text("UPDATE inv_label_prefixes SET description = :new "
                "WHERE letter = 'R' AND description = :old"), {"old": old, "new": new})


def upgrade():
    if not _has_table("inv_rental_orders"):
        op.create_table(
            "inv_rental_orders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("event_cycle_id", sa.Integer(),
                      sa.ForeignKey("event_cycles.id",
                                    name="fk_inv_rental_orders_event_cycle_id"),
                      nullable=False),
            sa.Column("vendor_name", sa.String(128), nullable=False),
            sa.Column("vendor_key", sa.String(128), nullable=False),
            sa.Column("reference", sa.String(128), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("closed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("created_by_user_id", sa.String(64), nullable=True),
        )
        op.create_index("ix_inv_rental_orders_event_cycle_id", "inv_rental_orders",
                        ["event_cycle_id"])
        op.create_index("ix_inv_rental_orders_vendor_key", "inv_rental_orders", ["vendor_key"])
    if not _has_table("inv_rental_lines"):
        op.create_table(
            "inv_rental_lines",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_id", sa.Integer(),
                      sa.ForeignKey("inv_rental_orders.id", name="fk_inv_rental_lines_order_id"),
                      nullable=False),
            sa.Column("item_id", sa.Integer(),
                      sa.ForeignKey("supply_items.id", name="fk_inv_rental_lines_item_id"),
                      nullable=False),
            sa.Column("model", sa.String(64), nullable=True),
            sa.Column("expected_count", sa.Integer(), nullable=False),
            sa.Column("scan_mode", sa.String(8), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint("expected_count > 0",
                               name="ck_inv_rental_lines_expected_positive"),
        )
        op.create_index("ix_inv_rental_lines_order_id", "inv_rental_lines", ["order_id"])
    if "rental_line_id" not in _unit_columns():
        with op.batch_alter_table("inv_units") as batch:
            batch.add_column(sa.Column("rental_line_id", sa.Integer(), nullable=True))
            batch.create_foreign_key(_UNIT_FK, "inv_rental_lines", ["rental_line_id"], ["id"])
        op.create_index(_UNIT_INDEX, "inv_units", ["rental_line_id"])
    _describe_r(OLD_TEXT, NEW_TEXT)


def downgrade():
    _describe_r(NEW_TEXT, OLD_TEXT)
    if "rental_line_id" in _unit_columns():
        op.drop_index(_UNIT_INDEX, table_name="inv_units")
        with op.batch_alter_table("inv_units") as batch:
            batch.drop_constraint(_UNIT_FK, type_="foreignkey")
            batch.drop_column("rental_line_id")
    if _has_table("inv_rental_lines"):
        op.drop_table("inv_rental_lines")
    if _has_table("inv_rental_orders"):
        op.drop_table("inv_rental_orders")
