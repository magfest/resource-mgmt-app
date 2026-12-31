"""Add the label code registry: prefixes, codes, old-code aliases and item label codes.

Revision ID: lc4q7r2m9x1t
Revises: ux9d4h7p2k5m
"""
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "lc4q7r2m9x1t"
down_revision = "ux9d4h7p2k5m"
branch_labels = None
depends_on = None

# Copied from app/seeds/bootstrap.py LABEL_PREFIXES; a migration never imports app code.
PREFIXES = (
    ("A", "Assets", "An owned asset. One code for the life of the asset."),
    ("R", "Rentals", "A rented asset. Not in use yet."),
    ("C", "Containers", "A tote, bin, pallet, cage or gaylord."),
    ("P", "Places", "A fixed place, such as a warehouse location."),
    ("Q", "Quantity items", "A counted catalog item. A scan opens the number pad."),
    ("E", "Expendables", "Not in use yet."),
)
_ACTIVE = "status = 'ACTIVE'"


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _item_columns():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("supply_items")}


def upgrade():
    tables = _tables()
    if "inv_label_prefixes" not in tables:
        op.create_table(
            "inv_label_prefixes",
            sa.Column("letter", sa.String(1), primary_key=True),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("description", sa.String(255), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    if "inv_label_codes" not in tables:
        op.create_table(
            "inv_label_codes",
            sa.Column("code", sa.String(16), primary_key=True),
            sa.Column("prefix", sa.String(1),
                      sa.ForeignKey("inv_label_prefixes.letter", name="fk_inv_label_codes_prefix"),
                      nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("entity_type", sa.String(16), nullable=True),
            sa.Column("entity_id", sa.Integer(), nullable=True),
            sa.Column("event_cycle_id", sa.Integer(),
                      sa.ForeignKey("event_cycles.id", name="fk_inv_label_codes_event_cycle_id"),
                      nullable=True),
            sa.Column("issued_at", sa.DateTime(), nullable=False),
            sa.Column("assigned_at", sa.DateTime(), nullable=True),
            sa.Column("retired_at", sa.DateTime(), nullable=True),
        )
        op.create_index("uq_inv_label_codes_active_entity", "inv_label_codes",
                        ["entity_type", "entity_id"], unique=True,
                        postgresql_where=sa.text(_ACTIVE), sqlite_where=sa.text(_ACTIVE))
    if "inv_label_aliases" not in tables:
        op.create_table(
            "inv_label_aliases",
            sa.Column("old_code", sa.String(64), primary_key=True),
            sa.Column("old_kind", sa.String(8), nullable=False),
            sa.Column("entity_type", sa.String(16), nullable=False),
            sa.Column("entity_id", sa.Integer(), nullable=False),
            sa.Column("new_code", sa.String(16),
                      sa.ForeignKey("inv_label_codes.code", name="fk_inv_label_aliases_new_code"),
                      nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("relabeled_at", sa.DateTime(), nullable=True),
        )
    if "label_code" not in _item_columns():
        with op.batch_alter_table("supply_items") as batch:
            batch.add_column(sa.Column("label_code", sa.String(16), nullable=True))
            batch.create_unique_constraint("uq_supply_items_label_code", ["label_code"])

    conn = op.get_bind()
    now = datetime.utcnow()
    for letter, name, description in PREFIXES:
        conn.execute(sa.text(
            "INSERT INTO inv_label_prefixes (letter, name, description, is_active, created_at) "
            "SELECT :letter, :name, :description, :active, :now "
            "WHERE NOT EXISTS (SELECT 1 FROM inv_label_prefixes WHERE letter = :letter)"),
            {"letter": letter, "name": name, "description": description, "active": True,
             "now": now})


def downgrade():
    if "label_code" in _item_columns():
        with op.batch_alter_table("supply_items") as batch:
            batch.drop_constraint("uq_supply_items_label_code", type_="unique")
            batch.drop_column("label_code")
    tables = _tables()
    if "inv_label_aliases" in tables:
        op.drop_table("inv_label_aliases")
    if "inv_label_codes" in tables:
        op.drop_index("uq_inv_label_codes_active_entity", table_name="inv_label_codes")
        op.drop_table("inv_label_codes")
    if "inv_label_prefixes" in tables:
        op.drop_table("inv_label_prefixes")
