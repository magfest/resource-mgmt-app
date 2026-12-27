"""Add pick tables and the item pick-at-pickup flag.

Revision ID: pk3t7w9r2m5c
Revises: sm7p2c9x4f6b
"""
import sqlalchemy as sa
from alembic import op

revision = "pk3t7w9r2m5c"
down_revision = "sm7p2c9x4f6b"
branch_labels = None
depends_on = None


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _big():
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _bigint_pk():
    return sa.Column("id", _big(), primary_key=True)


def upgrade():
    if "pick_at_pickup" not in _columns("supply_items"):
        with op.batch_alter_table("supply_items") as batch:
            batch.add_column(sa.Column("pick_at_pickup", sa.Boolean(), nullable=False,
                                       server_default=sa.false()))

    if not _has_table("inv_picks"):
        op.create_table(
            "inv_picks",
            _bigint_pk(),
            sa.Column("event_cycle_id", sa.Integer(), nullable=False),
            sa.Column("department_id", sa.Integer(), nullable=False),
            sa.Column("work_item_id", sa.Integer(), nullable=True),
            sa.Column("code", sa.String(64), nullable=False),
            sa.Column("kickoff_printed_at", sa.DateTime(), nullable=True),
            sa.Column("last_write_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["event_cycle_id"], ["event_cycles.id"],
                                    name="fk_inv_picks_event_cycle_id"),
            sa.ForeignKeyConstraint(["department_id"], ["departments.id"],
                                    name="fk_inv_picks_department_id"),
            sa.ForeignKeyConstraint(["work_item_id"], ["work_items.id"],
                                    name="fk_inv_picks_work_item_id", ondelete="SET NULL"),
            sa.UniqueConstraint("event_cycle_id", "code", name="uq_inv_picks_event_code"),
            sa.UniqueConstraint("work_item_id", name="uq_inv_picks_work_item_id"),
        )
        op.create_index("ix_inv_picks_event_cycle_id", "inv_picks", ["event_cycle_id"])
        op.create_index("ix_inv_picks_department_id", "inv_picks", ["department_id"])

    if not _has_table("inv_pick_totes"):
        op.create_table(
            "inv_pick_totes",
            _bigint_pk(),
            sa.Column("pick_id", _big(), nullable=False),
            sa.Column("container_id", sa.Integer(), nullable=False),
            sa.Column("event_cycle_id", sa.Integer(), nullable=False),
            sa.Column("added_at", sa.DateTime(), nullable=False),
            sa.Column("added_by_user_id", sa.String(64), nullable=True),
            sa.Column("label_printed_at", sa.DateTime(), nullable=True),
            sa.Column("label_rooms", sa.JSON(), nullable=True),
            sa.ForeignKeyConstraint(["pick_id"], ["inv_picks.id"],
                                    name="fk_inv_pick_totes_pick_id"),
            sa.ForeignKeyConstraint(["container_id"], ["inv_containers.id"],
                                    name="fk_inv_pick_totes_container_id"),
            sa.ForeignKeyConstraint(["event_cycle_id"], ["event_cycles.id"],
                                    name="fk_inv_pick_totes_event_cycle_id"),
            sa.UniqueConstraint("event_cycle_id", "container_id",
                                name="uq_inv_pick_totes_event_container"),
        )
        op.create_index("ix_inv_pick_totes_pick_id", "inv_pick_totes", ["pick_id"])
        op.create_index("ix_inv_pick_totes_container_id", "inv_pick_totes", ["container_id"])

    if not _has_table("inv_pick_entries"):
        op.create_table(
            "inv_pick_entries",
            _bigint_pk(),
            sa.Column("pick_id", _big(), nullable=False),
            sa.Column("tote_id", _big(), nullable=False),
            sa.Column("work_line_id", sa.Integer(), nullable=True),
            sa.Column("item_id", sa.Integer(), nullable=False),
            sa.Column("unit_id", sa.Integer(), nullable=True),
            sa.Column("quantity", sa.Integer(), nullable=False),
            sa.Column("from_container_id", sa.Integer(), nullable=True),
            sa.Column("allocation_created", sa.Boolean(), nullable=False,
                      server_default=sa.false()),
            sa.Column("performed_by_user_id", sa.String(64), nullable=True),
            sa.Column("shift_id", _big(), nullable=True),
            sa.Column("device_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["pick_id"], ["inv_picks.id"],
                                    name="fk_inv_pick_entries_pick_id"),
            sa.ForeignKeyConstraint(["tote_id"], ["inv_pick_totes.id"],
                                    name="fk_inv_pick_entries_tote_id"),
            sa.ForeignKeyConstraint(["work_line_id"], ["work_lines.id"],
                                    name="fk_inv_pick_entries_work_line_id",
                                    ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["item_id"], ["supply_items.id"],
                                    name="fk_inv_pick_entries_item_id"),
            sa.ForeignKeyConstraint(["unit_id"], ["inv_units.id"],
                                    name="fk_inv_pick_entries_unit_id"),
            sa.ForeignKeyConstraint(["from_container_id"], ["inv_containers.id"],
                                    name="fk_inv_pick_entries_from_container_id"),
            sa.ForeignKeyConstraint(["shift_id"], ["inv_shifts.id"],
                                    name="fk_inv_pick_entries_shift_id"),
            sa.ForeignKeyConstraint(["device_id"], ["inv_devices.id"],
                                    name="fk_inv_pick_entries_device_id"),
            sa.CheckConstraint("quantity > 0", name="ck_inv_pick_entries_quantity_positive"),
        )
        op.create_index("ix_inv_pick_entries_pick_id", "inv_pick_entries", ["pick_id"])
        op.create_index("ix_inv_pick_entries_tote_id", "inv_pick_entries", ["tote_id"])
        op.create_index("ix_inv_pick_entries_work_line_id", "inv_pick_entries",
                        ["work_line_id"])
        op.create_index("ix_inv_pick_entries_unit_id", "inv_pick_entries", ["unit_id"])
        op.create_index("ix_inv_pick_entries_shift_id", "inv_pick_entries", ["shift_id"])
        op.create_index("ix_inv_pick_entries_created_at", "inv_pick_entries", ["created_at"])


def downgrade():
    for table in ("inv_pick_entries", "inv_pick_totes", "inv_picks"):
        if _has_table(table):
            op.drop_table(table)
    if "pick_at_pickup" in _columns("supply_items"):
        with op.batch_alter_table("supply_items") as batch:
            batch.drop_column("pick_at_pickup")
