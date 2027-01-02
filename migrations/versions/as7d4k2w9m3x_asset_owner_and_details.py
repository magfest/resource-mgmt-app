"""Give every asset an owner, model, manufacturer and purchase details.

Model and TV Brand were typed fields on some asset types. Their values move to the
new columns and the fields turn off.

Revision ID: as7d4k2w9m3x
Revises: lr5b8q3x6d2h
"""
import re
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "as7d4k2w9m3x"
down_revision = "lr5b8q3x6d2h"
branch_labels = None
depends_on = None

_FK = "fk_inv_units_owner_department_id"
_INDEX = "ix_inv_units_owner_department_id"
# Typed field code to the column that replaces it.
_MOVES = {"MODEL": "model", "BRAND": "manufacturer"}

units_t = sa.table("inv_units", *(sa.column(c) for c in (
    "id", "item_id", "rental_line_id", "model", "manufacturer", "name_key", "name_sort")))
items_t = sa.table("supply_items", sa.column("id"), sa.column("gear_kind_id"))
lines_t = sa.table("inv_rental_lines", sa.column("id"), sa.column("model"))
fields_t = sa.table("inv_fields", sa.column("id"), sa.column("gear_kind_id"), sa.column("code"),
                    sa.column("is_active", sa.Boolean()))
values_t = sa.table("inv_unit_values", *(sa.column(c) for c in (
    "id", "unit_id", "field_id", "text_value")))
defaults_t = sa.table("inv_model_defaults", *(sa.column(c) for c in (
    "id", "item_id", "field_id", "text_value")))
notes_t = sa.table("inv_unit_notes", *(sa.column(c) for c in (
    "unit_id", "note_type", "source", "body")), sa.column("created_at", sa.DateTime()))


def _columns():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("inv_units")}


def _clean(text):
    return (text or "").strip()


def _move_field(conn, code, column):
    """Move one field's values to its column, note any second value, then fill from item defaults."""
    target = units_t.c[column]
    rows = conn.execute(
        sa.select(values_t.c.unit_id, values_t.c.text_value)
        .select_from(values_t.join(fields_t, fields_t.c.id == values_t.c.field_id)
                     .join(units_t, units_t.c.id == values_t.c.unit_id)
                     .join(items_t, items_t.c.id == units_t.c.item_id))
        .where(fields_t.c.code == code)
        # The value of the asset's present type comes first, then the newest.
        .order_by(values_t.c.unit_id,
                  sa.case((fields_t.c.gear_kind_id == items_t.c.gear_kind_id, 0), else_=1),
                  values_t.c.id.desc())).all()
    kept = {}
    for unit_id, raw in rows:
        text = _clean(raw)
        if not text:
            continue
        seen = kept.setdefault(unit_id, [])
        if text in seen:
            continue
        seen.append(text)
        if len(seen) == 1:
            conn.execute(units_t.update().where(units_t.c.id == unit_id).values({column: text}))
        else:
            conn.execute(notes_t.insert().values(
                unit_id=unit_id, note_type="ADMIN", source="EARLIER",
                body=f"Earlier {column}: {text}", created_at=datetime.utcnow()))

    defaults = conn.execute(
        sa.select(defaults_t.c.item_id, defaults_t.c.text_value)
        .select_from(defaults_t.join(fields_t, fields_t.c.id == defaults_t.c.field_id)
                     .join(items_t, items_t.c.id == defaults_t.c.item_id))
        .where(fields_t.c.code == code, fields_t.c.gear_kind_id == items_t.c.gear_kind_id)).all()
    # A rental line that names a model describes the asset better than the item does.
    rented = (sa.select(lines_t.c.id)
              .where(lines_t.c.model.isnot(None), lines_t.c.model != ""))
    for item_id, raw in defaults:
        if _clean(raw):
            conn.execute(units_t.update().where(
                units_t.c.item_id == item_id, target.is_(None),
                sa.or_(units_t.c.rental_line_id.is_(None),
                       units_t.c.rental_line_id.notin_(rented)))
                .values({column: _clean(raw)}))

    ids = sa.select(fields_t.c.id).where(fields_t.c.code == code)
    conn.execute(values_t.delete().where(values_t.c.field_id.in_(ids)))
    conn.execute(defaults_t.delete().where(defaults_t.c.field_id.in_(ids)))
    conn.execute(fields_t.update().where(fields_t.c.code == code).values(is_active=sa.false()))


def _move_values(conn):
    for code, column in _MOVES.items():
        _move_field(conn, code, column)


def _restore_values(conn):
    """Put the columns back into typed fields where the asset's type has that field."""
    for code, column in _MOVES.items():
        conn.execute(fields_t.update().where(fields_t.c.code == code).values(is_active=sa.true()))
        rows = conn.execute(
            sa.select(units_t.c.id, fields_t.c.id, units_t.c[column])
            .select_from(units_t.join(items_t, items_t.c.id == units_t.c.item_id)
                         .join(fields_t, fields_t.c.gear_kind_id == items_t.c.gear_kind_id))
            .where(fields_t.c.code == code, units_t.c[column].isnot(None))).all()
        for unit_id, field_id, text in rows:
            conn.execute(values_t.insert().values(
                unit_id=unit_id, field_id=field_id, text_value=text))


def _fill_sort(conn):
    """Match app.models.inventory.name_sort_key as of this revision."""
    rows = conn.execute(sa.select(units_t.c.id, units_t.c.name_key)
                        .where(units_t.c.name_key.isnot(None))).all()
    for unit_id, key in rows:
        padded = re.sub(r"[0-9]+", lambda m: (m[0].lstrip("0") or "0").zfill(8), key)
        conn.execute(units_t.update().where(units_t.c.id == unit_id).values(name_sort=padded))


def upgrade():
    if "owner_department_id" not in _columns():
        with op.batch_alter_table("inv_units") as batch:
            batch.add_column(sa.Column("owner_department_id", sa.Integer(), nullable=True))
            batch.add_column(sa.Column("model", sa.String(128), nullable=True))
            batch.add_column(sa.Column("manufacturer", sa.String(128), nullable=True))
            batch.add_column(sa.Column("purchase_date", sa.String(10), nullable=True))
            batch.add_column(sa.Column("purchase_cost_cents", sa.Integer(), nullable=True))
            batch.add_column(sa.Column("name_sort", sa.String(320), nullable=True))
            batch.create_foreign_key(_FK, "departments", ["owner_department_id"], ["id"])
        op.create_index(_INDEX, "inv_units", ["owner_department_id"])
    conn = op.get_bind()
    _move_values(conn)
    _fill_sort(conn)


def downgrade():
    if "owner_department_id" not in _columns():
        return
    _restore_values(op.get_bind())
    op.drop_index(_INDEX, table_name="inv_units")
    with op.batch_alter_table("inv_units") as batch:
        batch.drop_constraint(_FK, type_="foreignkey")
        for column in ("name_sort", "purchase_cost_cents", "purchase_date", "manufacturer",
                       "model", "owner_department_id"):
            batch.drop_column(column)
