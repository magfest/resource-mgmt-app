"""Asset types, their fields and dropdown options, as inventory admins manage them.

Nothing is deleted. A row that is turned off keeps its place on the items and assets
that use it and is not offered again. A code never changes once made, so a renamed
field is still the field that the old tech import writes to.
"""
from __future__ import annotations

import re

from app import db
from app.inventory.ledger import InventoryError
from app.models import InvField, InvFieldChoice, InvGearKind
from app.models.constants import (
    INV_FIELD_BOOL, INV_FIELD_CHOICE, INV_FIELD_NUMBER, INV_FIELD_TEXT,
)

# Columns on the asset replaced these typed fields, so they can never be turned back on.
RETIRED_CODES = ("MODEL", "BRAND")
NEW_FIELD_TYPES = (INV_FIELD_TEXT, INV_FIELD_NUMBER, INV_FIELD_CHOICE)
FIELD_TYPE_WORDS = {INV_FIELD_TEXT: "Text", INV_FIELD_NUMBER: "Number",
                    INV_FIELD_CHOICE: "Dropdown", INV_FIELD_BOOL: "Yes or no"}
NAME_MAX = InvField.name.type.length
OPTION_MAX = InvFieldChoice.label.type.length
MEASURE_MAX = InvField.unit_label.type.length
_CODE_MAX = InvField.code.type.length

_BUILT_IN = {"MODEL", "MANUFACTURER", "BRAND"}
# History and the asset page already use these names for something else.
_USED_BY_RMS = {"OWNER", "PURCHASE_DATE", "PURCHASE_COST", "NAME", "CONDITION", "ITEM",
                "CODES", "NOTES", "OLD_NOTES", "ASSET_TYPE", "ASSET_TAG", "VENDOR_TAG",
                "LABEL", "SERIAL_NUMBER", "MAC_ADDRESS"}


def listed_fields(kind: InvGearKind) -> list[InvField]:
    """The type's fields, those in use first, without the ones asset columns replaced."""
    fields = [f for f in kind.fields if f.code not in RETIRED_CODES]
    return sorted(fields, key=_order)


def _order(row) -> tuple:
    return (not row.is_active, row.position, row.id)


def listed_choices(field: InvField) -> list[InvFieldChoice]:
    return sorted(field.choices, key=_order)


def _clean(raw: str | None, limit: int, what: str) -> str:
    text = " ".join((raw or "").split())
    if not 1 <= len(text) <= limit:
        raise InventoryError(f"{what} needs a name of 1 to {limit} characters.")
    return text


def _clash(name: str, rows) -> str | None:
    """Why the name cannot be used beside these (name, is_active) rows, or None."""
    for other, is_active in rows:
        if other.casefold() == name.casefold():
            if is_active:
                return f"There is already one called {other}."
            return f"There is already one called {other}, turned off. Turn it back on instead."
    return None


def _refuse_clash(name: str, rows) -> None:
    refusal = _clash(name, rows)
    if refusal:
        raise InventoryError(refusal)


def _plain(name: str) -> str:
    """The name in the form of a code, so "Model #" is seen to be Model."""
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")


def _free_code(name: str, taken: set[str]) -> str:
    base = _plain(name)[:_CODE_MAX]
    if not base:
        raise InventoryError("A name needs at least one letter or number.")
    code, number = base, 2
    while code in taken:
        end = f"_{number}"
        code, number = base[:_CODE_MAX - len(end)] + end, number + 1
    return code


def _next_position(rows) -> int:
    return max((row.position for row in rows), default=-1) + 1


def _type_name(raw: str | None, but: InvGearKind | None = None) -> str:
    name = _clean(raw, NAME_MAX, "An asset type")
    _free_code(name, set())
    _refuse_clash(name, [(k.name, k.is_active) for k in db.session.query(InvGearKind)
                         if k is not but])
    return name


def add_type(name: str | None) -> InvGearKind:
    name = _type_name(name)
    kinds = db.session.query(InvGearKind).all()
    kind = InvGearKind(code=_free_code(name, {k.code for k in kinds}), name=name,
                       position=_next_position(kinds), is_active=True)
    db.session.add(kind)
    db.session.flush()
    return kind


def save_type(kind: InvGearKind, name: str | None, is_active: bool) -> None:
    kind.name = _type_name(name, but=kind)
    kind.is_active = is_active
    db.session.flush()


def _field_name(kind: InvGearKind, raw: str | None, but: InvField | None = None) -> str:
    """A usable field name. Only fields in use clash, so a turned-off name can be made again."""
    name = _clean(raw, NAME_MAX, "A detail")
    _free_code(name, set())
    if _plain(name) in _BUILT_IN:
        raise InventoryError("Every asset already has a Model and a Manufacturer.")
    if _plain(name) in _USED_BY_RMS:
        raise InventoryError(f"RMS already uses the name {name}. Pick another name.")
    _refuse_clash(name, [(f.name, True) for f in kind.fields if f.is_active and f is not but])
    return name


def _measure(field_type: str, raw: str | None) -> str | None:
    """What a number is measured in, such as W. Other kinds of field have none."""
    text = " ".join((raw or "").split())
    if field_type != INV_FIELD_NUMBER or not text:
        return None
    if len(text) > MEASURE_MAX:
        raise InventoryError(f"What it is measured in can be at most {MEASURE_MAX} characters.")
    return text


def add_field(kind: InvGearKind, name: str | None, field_type: str | None,
              unit_label: str | None, options: list[str] | None = None) -> InvField:
    """Add a field to the end of the type, with its options when it is a dropdown."""
    if field_type not in NEW_FIELD_TYPES:
        raise InventoryError("Pick what goes in it.")
    name = _field_name(kind, name)
    field = InvField(gear_kind_id=kind.id, name=name, field_type=field_type,
                     code=_free_code(name, {f.code for f in kind.fields}),
                     unit_label=_measure(field_type, unit_label),
                     position=_next_position(kind.fields), is_active=True)
    db.session.add(field)
    db.session.flush()
    db.session.expire(kind, ["fields"])
    if field_type == INV_FIELD_CHOICE:
        for label in options or []:
            add_choice(field, label)
    return field


def save_field(field: InvField, name: str | None, unit_label: str | None,
               is_active: bool) -> None:
    """Save everything about a field but its kind, which its stored values depend on."""
    measure = _measure(field.field_type, unit_label)
    if is_active or " ".join((name or "").split()) != field.name:
        field.name = _field_name(field.gear_kind, name, but=field)
    field.unit_label = measure
    field.is_active = is_active
    db.session.flush()


def _option_label(field: InvField, raw: str | None, but: InvFieldChoice | None = None) -> str:
    label = _clean(raw, OPTION_MAX, "An option")
    _refuse_clash(label, [(c.label, c.is_active) for c in field.choices if c is not but])
    return label


def add_choice(field: InvField, label: str | None) -> InvFieldChoice:
    choice = InvFieldChoice(field_id=field.id, label=_option_label(field, label),
                            position=_next_position(field.choices), is_active=True)
    db.session.add(choice)
    db.session.flush()
    db.session.expire(field, ["choices"])
    return choice


def save_choice(choice: InvFieldChoice, label: str | None, is_active: bool) -> None:
    choice.label = _option_label(choice.field, label, but=choice)
    choice.is_active = is_active
    db.session.flush()


def move(row, siblings: list, step: int) -> None:
    """Move a row in use one place up (-1) or down (1), then renumber every sibling."""
    live = [s for s in siblings if s.is_active]
    if row in live:
        here = live.index(row)
        there = here + step
        if 0 <= there < len(live):
            live[here], live[there] = live[there], live[here]
    for position, sibling in enumerate(live + [s for s in siblings if not s.is_active]):
        sibling.position = position
    db.session.flush()
