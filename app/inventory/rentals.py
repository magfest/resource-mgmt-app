"""Rented assets, received one at a time against a vendor's order.

A line says how many are expected and which numbers to scan. Every receipt makes
an asset with an R code; a label prints only when someone asks, or when the asset
has no other number. Returns are not built: an earlier rental's vendor tag stays
in use until its asset is retired. Nothing here commits.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload

from app import db
from app.inventory import labels
from app.inventory.codes import SIGN_IN_CARD, barcode_forms, is_card_code, normalize_code
from app.inventory.ledger import Actor, InventoryError, add_unit
from app.inventory.people import actor_name, names_for
from app.inventory.printing import local_when
from app.inventory.receive import AlreadyReceived, label_answer, label_job
from app.models import (
    InvMovement, InvPrintJob, InvRentalLine, InvRentalOrder, InvUnit, InvUnitIdentifier,
    SupplyItem,
)
from app.models.constants import (
    INV_ACTION_ADD, INV_CODE_ENTITY_UNIT, INV_CONDITION_RETIRED, INV_IDENT_FESTOPS_LABEL,
    INV_IDENT_MAGFEST_TAG, INV_IDENT_SERIAL, INV_IDENT_VENDOR_TAG, INV_JOB_CANCELLED,
    INV_JOB_CLAIMED, INV_JOB_FAILED, INV_JOB_QUEUED, INV_JOB_SENT, INV_OWNERSHIP_RENTED,
    INV_RENTAL_SCAN_MODES,
)

STEP_TAG = "tag"
STEP_SERIAL = "serial"
_STEP_KINDS = {STEP_TAG: INV_IDENT_VENDOR_TAG, STEP_SERIAL: INV_IDENT_SERIAL}
_LABEL_WORDS = {INV_JOB_QUEUED: "Waiting", INV_JOB_CLAIMED: "Waiting", INV_JOB_SENT: "Printed",
                INV_JOB_FAILED: "Failed"}
MAX_NUMBER = 64
MAX_EXPECTED = 5000

CLOSED = "That rental is closed."
CHANGED = "That rental just changed. Scan it again."
NO_RENTAL = "Pick a rental."
NEEDS_LABEL = "No tag or serial. It needs a label."
SAME_NUMBER = "That is the same number as the vendor tag. Scan the SERIAL."
TOO_LONG = f"That number is longer than {MAX_NUMBER} characters."
IN_USE = "{code} is already used for something else in RMS. Tap Skip and print a label."


def _text(value, limit: int, what: str) -> str | None:
    """Trim and collapse spaces; None when blank."""
    text = " ".join((value or "").split())
    if len(text) > limit:
        raise InventoryError(f"{what} can be at most {limit} characters.")
    return text or None


def _vendor(name) -> tuple[str, str]:
    """Return the vendor's spelling and key, reusing the spelling of its first order."""
    typed = _text(name, 128, "The vendor name")
    if typed is None:
        raise InventoryError("Enter the vendor.")
    key = typed.lower()
    known = (db.session.query(InvRentalOrder.vendor_name).filter_by(vendor_key=key)
             .order_by(InvRentalOrder.id).first())
    return (known[0] if known else typed), key


def _lock_orders(order_id: int, *vendor_keys: str) -> None:
    """Lock an order and every order of these vendors, and reload them.

    No index makes a vendor tag unique, so receipts and vendor edits take turns here.
    """
    (db.session.query(InvRentalOrder)
     .filter(or_(InvRentalOrder.id == order_id, InvRentalOrder.vendor_key.in_(vendor_keys)))
     .order_by(InvRentalOrder.id).with_for_update().populate_existing().all())


def create_order(event_cycle_id: int, vendor, reference, notes, user_id) -> InvRentalOrder:
    name, key = _vendor(vendor)
    order = InvRentalOrder(event_cycle_id=event_cycle_id, vendor_name=name, vendor_key=key,
                           reference=_text(reference, 128, "The order number"),
                           notes=(notes or "").strip() or None, created_by_user_id=user_id)
    db.session.add(order)
    db.session.flush()
    return order


def _taken_by_vendor(order: InvRentalOrder, vendor_name: str) -> str | None:
    """A tag on this order that another asset in use from the named vendor already has."""
    ours = (db.session.query(InvUnit.id)
            .join(InvRentalLine, InvRentalLine.id == InvUnit.rental_line_id)
            .filter(InvRentalLine.order_id == order.id))
    active = (InvUnitIdentifier.kind == INV_IDENT_VENDOR_TAG,
              InvUnitIdentifier.retired_at.is_(None))
    tags = (db.session.query(InvUnitIdentifier.normalized_value)
            .filter(*active, InvUnitIdentifier.unit_id.in_(ours)))
    found = (db.session.query(InvUnitIdentifier.normalized_value)
             .join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id)
             .filter(*active, InvUnit.vendor_name == vendor_name, InvUnit.id.notin_(ours),
                     InvUnitIdentifier.normalized_value.in_(tags))
             .order_by(InvUnitIdentifier.normalized_value).first())
    return found[0] if found else None


def update_order(order: InvRentalOrder, vendor, reference, notes) -> None:
    """Change an order's vendor, number and notes, and the assets already received on it.

    A new spelling of the same vendor reaches every order of that vendor, so they keep one.
    """
    typed = _text(vendor, 128, "The vendor name") or ""
    _lock_orders(order.id, order.vendor_key, typed.lower())
    respelled = typed.lower() == order.vendor_key
    name, key = (typed, order.vendor_key) if respelled else _vendor(vendor)
    reference = _text(reference, 128, "The order number")
    tag = _taken_by_vendor(order, name)
    if tag is not None:
        raise InventoryError(f"{name} already has an asset in use with the tag {tag}. "
                             f"Nothing was changed.")
    renamed = (db.session.query(InvRentalOrder).filter_by(vendor_key=key).all()
               if respelled else [order])
    order.reference, order.notes = reference, (notes or "").strip() or None
    for changed in renamed:
        changed.vendor_name, changed.vendor_key = name, key
        for unit in (db.session.query(InvUnit)
                     .join(InvRentalLine, InvRentalLine.id == InvUnit.rental_line_id)
                     .filter(InvRentalLine.order_id == changed.id)):
            unit.vendor_name, unit.rental_reference = name, changed.reference
    db.session.flush()


def set_closed(order: InvRentalOrder, closed: bool) -> None:
    """Close an order, which hides it from the scanner, or open it again."""
    _lock_orders(order.id)
    if closed != (order.closed_at is not None):
        order.closed_at = datetime.utcnow() if closed else None
    db.session.flush()


def lines_with_receipts(line_ids) -> set[int]:
    """The lines that ever received an asset, undone and retired ones included."""
    return {line_id for (line_id,) in db.session.query(InvUnit.rental_line_id)
            .filter(InvUnit.rental_line_id.in_(list(line_ids))).distinct()}


def delete_order(order: InvRentalOrder) -> None:
    _lock_orders(order.id)
    if lines_with_receipts(line.id for line in order.lines):
        raise InventoryError("Something was received on this order, so it cannot be deleted. "
                             "Close it instead.")
    for line in list(order.lines):
        db.session.delete(line)
    db.session.flush()
    db.session.expire(order, ["lines"])
    db.session.delete(order)
    db.session.flush()


def _line_values(item, model, expected_count, scan_mode, keep_item_id=None) -> dict:
    """Check a line's values. A line may keep an item that has since been turned off."""
    if item is None or (item.id != keep_item_id
                        and not (item.is_active and item.is_serialized)):
        raise InventoryError("Pick an active item that is tracked as assets.")
    if type(expected_count) is not int or not 1 <= expected_count <= MAX_EXPECTED:
        raise InventoryError(f"Expect 1 to {MAX_EXPECTED}.")
    if scan_mode not in INV_RENTAL_SCAN_MODES:
        raise InventoryError("Pick what to scan.")
    return {"item_id": item.id, "model": _text(model, 64, "The model"),
            "expected_count": expected_count, "scan_mode": scan_mode}


def add_line(order: InvRentalOrder, item, model, expected_count, scan_mode) -> InvRentalLine:
    line = InvRentalLine(order_id=order.id,
                         **_line_values(item, model, expected_count, scan_mode))
    db.session.add(line)
    db.session.flush()
    db.session.expire(order, ["lines"])
    return line


def update_line(line: InvRentalLine, item, model, expected_count, scan_mode) -> None:
    """Change a line. Assets already received show the new model at once."""
    _lock_orders(line.order_id)
    values = _line_values(item, model, expected_count, scan_mode, keep_item_id=line.item_id)
    if values["item_id"] != line.item_id and lines_with_receipts([line.id]):
        raise InventoryError("Something was received on this line, so its item cannot change.")
    for name, value in values.items():
        setattr(line, name, value)
    db.session.flush()


def delete_line(line: InvRentalLine) -> None:
    _lock_orders(line.order_id)
    if lines_with_receipts([line.id]):
        raise InventoryError("Something was received on this line, so it cannot be deleted.")
    order = line.order
    db.session.delete(line)
    db.session.flush()
    db.session.expire(order, ["lines"])


def open_lines(event_cycle_id: int) -> list[InvRentalLine]:
    """Lines the scanner may receive: order not closed, item still in use."""
    return (db.session.query(InvRentalLine)
            .join(InvRentalOrder, InvRentalOrder.id == InvRentalLine.order_id)
            .join(SupplyItem, SupplyItem.id == InvRentalLine.item_id)
            .filter(InvRentalOrder.event_cycle_id == event_cycle_id,
                    InvRentalOrder.closed_at.is_(None), SupplyItem.is_active.is_(True),
                    SupplyItem.is_serialized.is_(True))
            .order_by(InvRentalOrder.vendor_name, InvRentalLine.id).all())


def received_counts(line_ids) -> dict[int, int]:
    """Each line's assets that are not retired, so an undone receipt is not counted."""
    ids = list(line_ids)
    counts = dict.fromkeys(ids, 0)
    if ids:
        counts.update(dict(
            db.session.query(InvUnit.rental_line_id, func.count(InvUnit.id))
            .filter(InvUnit.rental_line_id.in_(ids),
                    InvUnit.condition != INV_CONDITION_RETIRED)
            .group_by(InvUnit.rental_line_id).all()))
    return counts


def _holders(kind: str, normalized: str):
    """Assets in use that hold this active number."""
    return (db.session.query(InvUnit)
            .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id)
            .filter(InvUnitIdentifier.kind == kind,
                    InvUnitIdentifier.normalized_value == normalized,
                    InvUnitIdentifier.retired_at.is_(None),
                    InvUnit.condition != INV_CONDITION_RETIRED)
            .order_by(InvUnit.id))


def _means_something_else(code: str) -> bool:
    if labels.is_label(code) or _holders(INV_IDENT_MAGFEST_TAG, code).first() is not None:
        return True
    return (db.session.query(SupplyItem.id)
            .filter(SupplyItem.barcode.in_(barcode_forms(code))).first()) is not None


def _same_piece(line: InvRentalLine, step: str, code: str) -> InvUnit | None:
    """An asset in use that carries this code as another of its numbers."""
    labelled = _holders(INV_IDENT_FESTOPS_LABEL, code).first()
    if labelled is not None:
        return labelled
    rented = InvUnit.ownership == INV_OWNERSHIP_RENTED
    other_kind = INV_IDENT_SERIAL if step == STEP_TAG else INV_IDENT_VENDOR_TAG
    return (_holders(INV_IDENT_MAGFEST_TAG, code).filter(rented).first()
            or _holders(other_kind, code).filter(
                rented, InvUnit.vendor_name == line.order.vendor_name).first())


def check_code(line: InvRentalLine, step: str, code: str) -> None:
    """Refuse a number that is a repeat or already means something else. Reads only.

    A vendor tag repeats within its vendor and a serial within its item. A piece can carry
    several barcodes, so its R code, or its tag scanned as a serial, is a repeat too. Tags
    can be bare digits, such as 0001234, so the whole text is compared, never its value.
    """
    if step not in _STEP_KINDS:
        raise InventoryError("Scan a code.")
    if line.order.closed_at is not None:
        raise InventoryError(CLOSED)
    normalized = normalize_code(code)
    if not normalized:
        raise InventoryError("Scan a code.")
    if is_card_code(normalized):
        raise InventoryError(SIGN_IN_CARD)
    if len(normalized) > MAX_NUMBER:
        raise InventoryError(TOO_LONG)
    held = _holders(_STEP_KINDS[step], normalized)
    held = held.filter(InvUnit.vendor_name == line.order.vendor_name if step == STEP_TAG
                       else InvUnit.item_id == line.item_id)
    unit = held.first() or _same_piece(line, step, normalized)
    if unit is not None:
        raise AlreadyReceived(unit)
    if _means_something_else(normalized):
        raise InventoryError(IN_USE.format(code=normalized))


def _locked_line(line_id) -> InvRentalLine:
    """Lock the line's vendor, then return the line as it is now.

    An edit may have committed during the wait, so the line and vendor are checked again.
    """
    line = db.session.get(InvRentalLine, line_id) if type(line_id) is int else None
    if line is None:
        raise InventoryError(NO_RENTAL)
    vendor_key = line.order.vendor_key
    _lock_orders(line.order_id, vendor_key)
    line = (db.session.query(InvRentalLine).filter_by(id=line_id).populate_existing().first())
    if line is None:
        raise InventoryError(NO_RENTAL)
    if line.order.vendor_key != vendor_key:
        raise InventoryError(CHANGED)
    if line.order.closed_at is not None:
        raise InventoryError(CLOSED)
    return line


def receive_rental(line_id, actor: Actor, tag=None, serial=None, container=None,
                   print_label: bool = False, client_request_id=None) -> dict:
    """Create one rented asset on a line. The caller rolls back on a refusal.

    `shared` in the answer means another asset holds the same vendor tag, so a scan of
    the tag alone cannot tell the two apart.
    """
    tag, serial = (tag or "").strip() or None, (serial or "").strip() or None
    line = _locked_line(line_id)
    if not line.item.is_active or not line.item.is_serialized:
        raise InventoryError(f"{line.item.item_name} is not in use.")
    if container is not None and not container.is_active:
        raise InventoryError(f"{container.label_code} is not in use.")
    if tag and serial and normalize_code(tag) == normalize_code(serial):
        raise InventoryError(SAME_NUMBER)
    if not tag and not serial and not print_label:
        raise InventoryError(NEEDS_LABEL)
    if tag:
        check_code(line, STEP_TAG, tag)
    if serial:
        check_code(line, STEP_SERIAL, serial)
    shared = bool(tag) and _holders(INV_IDENT_VENDOR_TAG, normalize_code(tag)).first() is not None
    code = labels.mint(labels.PREFIX_RENTAL, 1, event_cycle_id=line.order.event_cycle_id)[0]
    identifiers = [(INV_IDENT_FESTOPS_LABEL, code)]
    if tag:
        identifiers.append((INV_IDENT_VENDOR_TAG, tag))
    if serial:
        identifiers.append((INV_IDENT_SERIAL, serial))
    unit = add_unit(line.item, container, actor, identifiers, rental_line=line)
    labels.bind(code, INV_CODE_ENTITY_UNIT, unit.id)
    label = label_answer(unit, label_job(unit, actor, client_request_id)) if print_label else None
    return {"code": code, "unit_id": unit.id, "tag": tag, "serial": serial,
            "received": received_counts([line.id])[line.id], "expected": line.expected_count,
            "shared": shared, "label": label}


def count_words(received: int, expected: int) -> str:
    text = f"{received} of {expected} received"
    if received < expected:
        return f"{text}, {expected - received} to come"
    return f"{text}, {received - expected} extra" if received > expected else text


def line_rows(line: InvRentalLine, q: str = "") -> list[dict]:
    """The line's assets that are not retired, newest first.

    `q` matches part of the R code, vendor tag or serial. `label` is the state of the
    newest label job, or blank when none was asked for.
    """
    units = (db.session.query(InvUnit).options(selectinload(InvUnit.identifiers))
             .filter(InvUnit.rental_line_id == line.id,
                     InvUnit.condition != INV_CONDITION_RETIRED)
             .order_by(InvUnit.id.desc()).all())
    mine = db.session.query(InvUnit.id).filter(InvUnit.rental_line_id == line.id)
    added = {m.unit_id: m for m in db.session.query(InvMovement)
             .options(joinedload(InvMovement.shift))
             .filter(InvMovement.action == INV_ACTION_ADD, InvMovement.unit_id.in_(mine))}
    # Ordered oldest first, so the newest job of each asset is the one kept.
    jobs = dict(db.session.query(InvPrintJob.unit_id, InvPrintJob.status)
                .filter(InvPrintJob.unit_id.in_(mine), InvPrintJob.status != INV_JOB_CANCELLED)
                .order_by(InvPrintJob.id).all())
    names = names_for(m.performed_by_user_id for m in added.values())
    wanted = normalize_code(q)
    rows = []
    for unit in units:
        values = {i.kind: i.value for i in unit.identifiers if i.retired_at is None}
        code, tag, serial = (values.get(kind, "") for kind in
                             (INV_IDENT_FESTOPS_LABEL, INV_IDENT_VENDOR_TAG, INV_IDENT_SERIAL))
        if wanted and not any(wanted in value.upper() for value in (code, tag, serial)):
            continue
        movement = added.get(unit.id)
        rows.append({
            "unit_id": unit.id, "code": code, "tag": tag, "serial": serial,
            "label": _LABEL_WORDS.get(jobs.get(unit.id), ""),
            "received": local_when(unit.created_at),
            "who": actor_name(movement.performed_by_user_id, movement.shift, names)
            if movement else ""})
    return rows
