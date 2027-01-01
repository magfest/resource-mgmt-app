"""Add one owned asset from a typed form.

The asset is made by receive_unit, so a repeat tag or serial is refused here exactly as
it is at the Receive station. Nothing here commits.
"""
from __future__ import annotations

from app import db
from app.inventory.asset_details import set_details
from app.inventory.checks import require_serial_shape
from app.inventory.codes import normalize_code
from app.inventory.ledger import Actor, InventoryError, add_identifier
from app.inventory.names import set_unit_name
from app.inventory.receive import label_job, receive_unit
from app.inventory.unit_fields import active_fields, set_unit_value
from app.models import InvContainer, InvUnit, SupplyItem
from app.models.constants import INV_IDENT_MAC


def _row(model, raw: str | None):
    """The row a select names, or None when the value is not an id."""
    text = (raw or "").strip()
    return db.session.get(model, int(text)) if text.isascii() and text.isdigit() else None


def add_asset(form, actor: Actor, *, with_cost: bool) -> dict:
    """Make one asset from the form and return its `unit_id` and `code`.

    Only the item is required. The caller rolls back on a refusal, which also frees the
    A code, so one bad value leaves nothing behind.
    """
    item = _row(SupplyItem, form.get("item_id"))
    if item is None:
        raise InventoryError("Pick an item.")
    place = _row(InvContainer, form.get("place_id"))
    if place is None and (form.get("place_id") or "").strip():
        raise InventoryError("Pick a location from the list.")
    serial = (form.get("serial") or "").strip()
    if serial:
        require_serial_shape(serial, normalize_code(serial))
    made = receive_unit(item, actor, tag=form.get("tag"), serial=serial, container=place,
                        queue_label=False)
    unit = db.session.get(InvUnit, made["unit_id"])
    if (form.get("mac") or "").strip():
        add_identifier(unit, INV_IDENT_MAC, form["mac"])
    set_details(unit, form, with_cost=with_cost)
    set_unit_name(unit, form.get("name"))
    for field in active_fields(item.gear_kind):
        # A box left blank clears the item's default; a box not on the form keeps it.
        if f"field_{field.id}" in form:
            set_unit_value(unit, field, form[f"field_{field.id}"])
    db.session.flush()
    if form.get("print_label"):
        # Queued last, so the label carries the details typed above.
        label_job(unit, actor, None)
    return made
