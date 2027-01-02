"""LensRentals orders: sealed boxes received by tracking number for one department.

The saved manifest page lists the boxes; app/inventory/lr_manifest.py reads it.
FestOps receives and hands over whole boxes, so pieces are never assets. Every
write locks the order before its boxes. Nothing here commits.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload

from app import db
from app.inventory.audit import audit_who
from app.inventory.ledger import Actor, InventoryError
from app.inventory.lr_manifest import (
    Manifest, ManifestBox, Piece, check_tracking, normalize_tracking, pieces_from_json,
    pieces_json,
)
from app.inventory.printing import local_iso
from app.models import ConfigAuditEvent, Department, EventCycle, InvLrBox, InvLrOrder

UNKNOWN_BOX = "Not on a LensRentals order. Set it aside and tell an inventory admin."
TWO_BOXES = "This matches more than one box. Tell an inventory admin."
NOT_RECEIVED = "That box is not marked as received."
NOT_YOURS = "someone else marked that box as received. Ask an inventory admin."
GEAR_HEADER = ["Order", "Box", "Tracking", "Box received", "Level", "Item", "Number"]

# FedEx tracking numbers are 12 digits or more. The long barcode on its label is believed
# to end with one; no real FedEx label had been scanned as of December 2026.
MIN_ENDING = 12
MAX_SCAN = 64
ENTITY_ORDER = "inv_lr_order"
ENTITY_BOX = "inv_lr_box"


class BoxAlreadyReceived(InventoryError):
    """A repeat scan. `already` rides along in the scanner's answer."""

    def __init__(self, box: InvLrBox):
        super().__init__("Already received")
        self.already = box_answer(box)


@dataclass(frozen=True)
class UploadPlan:
    """What saving a manifest would do. `added` and `kept` are the page's boxes."""
    order: InvLrOrder | None
    added: tuple[ManifestBox, ...]
    kept: tuple[ManifestBox, ...]
    removed: tuple[InvLrBox, ...]
    flagged: tuple[InvLrBox, ...]


def _audit(entity: str, entity_id: int, action: str, changes: dict, who: str) -> None:
    db.session.add(ConfigAuditEvent(entity_type=entity, entity_id=str(entity_id), action=action,
                                    changes_json=json.dumps(changes), created_by_user_id=who))


def _locked(order_id: int) -> InvLrOrder | None:
    """Lock an order and then its boxes, and return them as they are now."""
    order = (db.session.query(InvLrOrder).filter_by(id=order_id)
             .with_for_update().populate_existing().first())
    if order is not None:
        db.session.expire(order, ["boxes"])
        (db.session.query(InvLrBox).filter_by(order_id=order_id).order_by(InvLrBox.id)
         .with_for_update().populate_existing().all())
    return order


def _notes(value) -> str | None:
    return (value or "").strip() or None


def _event_and_department(event_id, department_id) -> tuple[int, int]:
    event = db.session.get(EventCycle, event_id or 0)
    if event is None or not event.is_active:
        raise InventoryError("Pick an event.")
    department = db.session.get(Department, department_id or 0)
    if department is None or not department.is_active:
        raise InventoryError("Pick a department.")
    return event.id, department.id


def pieces(box: InvLrBox) -> tuple[Piece, ...]:
    return pieces_from_json(box.contents_json)


def _refuse_taken(trackings, order_id: int | None) -> None:
    """Refuse a tracking number that another order already has."""
    taken = (db.session.query(InvLrBox).options(joinedload(InvLrBox.order))
             .filter(InvLrBox.tracking.in_(list(trackings)),
                     InvLrBox.order_id != (order_id or 0))
             .order_by(InvLrBox.id).first())
    if taken is not None:
        raise InventoryError(f"{taken.tracking} is already on order {taken.order.order_number}. "
                             f"Nothing was saved.")


def _plan(manifest: Manifest, order: InvLrOrder | None) -> UploadPlan:
    _refuse_taken([box.tracking for box in manifest.boxes], order.id if order else None)
    held = {box.tracking: box for box in order.boxes} if order else {}
    listed = {box.tracking for box in manifest.boxes}
    gone = [box for tracking, box in held.items() if tracking not in listed]
    return UploadPlan(
        order=order,
        added=tuple(box for box in manifest.boxes if box.tracking not in held),
        kept=tuple(box for box in manifest.boxes if box.tracking in held),
        removed=tuple(box for box in gone if box.received_at is None),
        flagged=tuple(box for box in gone if box.received_at is not None))


def plan_upload(manifest: Manifest) -> UploadPlan:
    """Say what saving this manifest would do. Reads only."""
    return _plan(manifest, db.session.query(InvLrOrder)
                 .filter_by(order_number=manifest.order_number).first())


def apply_upload(manifest: Manifest, event_id, department_id, user_id) -> InvLrOrder:
    """Save a manifest as a new order, or as the newest page of the order it names.

    An existing order keeps its event, department, notes and receipts. The plan is made
    again under the lock, so a box received since the preview is flagged, not deleted.
    """
    known = (db.session.query(InvLrOrder.id)
             .filter_by(order_number=manifest.order_number).first())
    order = _locked(known[0]) if known else None
    if order is None:
        order = create_order(event_id, department_id, manifest.order_number, None, user_id)
    plan = _plan(manifest, order)
    for box in plan.removed:
        db.session.delete(box)
    for box in plan.flagged:
        box.off_page = True
    held = {box.tracking: box for box in order.boxes}
    for listed in manifest.boxes:
        box = held.get(listed.tracking)
        if box is None:
            box = InvLrBox(order_id=order.id, tracking=listed.tracking)
            db.session.add(box)
        box.box_number, box.size = listed.number, listed.size or None
        box.carrier, box.off_page = listed.carrier or None, False
        box.contents_json = pieces_json(listed.pieces)
    order.uploaded_at = datetime.utcnow()
    _audit(ENTITY_ORDER, order.id, "UPLOAD", {
        "added": [box.tracking for box in plan.added],
        "removed": [box.tracking for box in plan.removed],
        "flagged": [box.tracking for box in plan.flagged]}, user_id)
    db.session.flush()
    db.session.expire(order, ["boxes"])
    return order


def create_order(event_id, department_id, order_number, notes, user_id) -> InvLrOrder:
    event_id, department_id = _event_and_department(event_id, department_id)
    number = "".join((order_number or "").split()).lstrip("#").upper()
    if not number or len(number) > 32:
        raise InventoryError("Enter the order number, up to 32 characters.")
    if db.session.query(InvLrOrder.id).filter_by(order_number=number).first():
        raise InventoryError(f"Order {number} is already in RMS.")
    order = InvLrOrder(event_cycle_id=event_id, department_id=department_id, order_number=number,
                       notes=_notes(notes), created_by_user_id=user_id)
    db.session.add(order)
    db.session.flush()
    return order


def update_order(order: InvLrOrder, event_id, department_id, notes, user_id) -> None:
    """Change an order's event, department and notes. Its boxes and receipts go with it."""
    if event_id != order.event_cycle_id or department_id != order.department_id:
        event_id, department_id = _event_and_department(event_id, department_id)
    _locked(order.id)
    changes = {}
    for name, value in (("event_cycle_id", event_id), ("department_id", department_id),
                        ("notes", _notes(notes))):
        if getattr(order, name) != value:
            changes[name] = {"old": getattr(order, name), "new": value}
            setattr(order, name, value)
    if changes:
        _audit(ENTITY_ORDER, order.id, "UPDATE", changes, user_id)
    db.session.flush()


def delete_order(order: InvLrOrder, user_id) -> None:
    _locked(order.id)
    if any(box.received_at for box in order.boxes):
        raise InventoryError("A box on this order is marked as received, so the order cannot be "
                             "deleted.")
    _audit(ENTITY_ORDER, order.id, "DELETE", {"order_number": order.order_number}, user_id)
    for box in list(order.boxes):
        db.session.delete(box)
    db.session.flush()
    db.session.expire(order, ["boxes"])
    db.session.delete(order)
    db.session.flush()


def _set_box(box: InvLrBox, box_number, tracking, notes) -> None:
    if type(box_number) is not int or not 0 <= box_number <= 999999:
        raise InventoryError("Enter the box number.")
    tracking = check_tracking(tracking)
    taken = (db.session.query(InvLrBox).options(joinedload(InvLrBox.order))
             .filter(InvLrBox.tracking == tracking, InvLrBox.id != (box.id or 0)).first())
    if taken is not None:
        raise InventoryError(f"{tracking} is already on order {taken.order.order_number}.")
    box.box_number, box.tracking, box.notes = box_number, tracking, _notes(notes)


def add_box(order: InvLrOrder, box_number, tracking, notes) -> InvLrBox:
    _locked(order.id)
    box = InvLrBox(order_id=order.id)
    _set_box(box, box_number, tracking, notes)
    db.session.add(box)
    db.session.flush()
    db.session.expire(order, ["boxes"])
    return box


def update_box(box: InvLrBox, box_number, tracking, notes) -> None:
    order = _locked(box.order_id)
    _set_box(box, box_number, tracking, notes)
    db.session.flush()
    db.session.expire(order, ["boxes"])


def delete_box(box: InvLrBox) -> None:
    order = _locked(box.order_id)
    if box.received_at is not None:
        raise InventoryError("That box is marked as received, so it cannot be deleted.")
    db.session.delete(box)
    db.session.flush()
    db.session.expire(order, ["boxes"])


def find_box(code: str | None) -> InvLrBox | None:
    """Find a box by its shipping label, or None. Refuses a scan that fits two boxes.

    An exact tracking number wins. A longer all-digit scan also matches a stored number
    it ends with; a UPS number has letters and matches only whole.
    """
    scan = normalize_tracking(code)
    if not scan or len(scan) > MAX_SCAN:
        return None
    exact = db.session.query(InvLrBox).filter_by(tracking=scan).first()
    if exact is not None or not (scan.isascii() and scan.isdigit()):
        return exact
    endings = [scan[-n:] for n in range(MIN_ENDING, len(scan))]
    found = db.session.query(InvLrBox).filter(InvLrBox.tracking.in_(endings)).limit(2).all()
    if len(found) > 1:
        raise InventoryError(TWO_BOXES)
    return found[0] if found else None


def box_counts(order_ids) -> dict[int, tuple[int, int]]:
    """Each order's boxes received and boxes in all."""
    ids = list(order_ids)
    counts = dict.fromkeys(ids, (0, 0))
    if ids:
        for order_id, here, total in (
                db.session.query(InvLrBox.order_id, func.count(InvLrBox.received_at),
                                 func.count(InvLrBox.id))
                .filter(InvLrBox.order_id.in_(ids)).group_by(InvLrBox.order_id)):
            counts[order_id] = (here, total)
    return counts


def box_answer(box: InvLrBox) -> dict:
    """The box and its order's count, as the scanner shows them."""
    here, total = box_counts([box.order_id])[box.order_id]
    return {"box_id": box.id, "department": box.order.department.name,
            "order_number": box.order.order_number, "box_number": box.box_number,
            "received": here, "total": total}


def _mark(box: InvLrBox, actor: Actor | None) -> None:
    box.received_at = datetime.utcnow() if actor else None
    box.received_by_user_id = actor.user_id if actor else None
    box.received_shift_id = actor.shift_id if actor else None
    db.session.flush()


def receive_box(code: str | None, actor: Actor) -> dict:
    """Mark the scanned box as received and return its order's new count."""
    found = find_box(code)
    if found is None:
        raise InventoryError(UNKNOWN_BOX)
    box_id = found.id
    _locked(found.order_id)
    # Another scanner or a newer upload may have finished during the wait.
    box = db.session.query(InvLrBox).filter_by(id=box_id).first()
    if box is None:
        raise InventoryError(UNKNOWN_BOX)
    if box.received_at is not None:
        raise BoxAlreadyReceived(box)
    _mark(box, actor)
    return box_answer(box)


def set_received(box: InvLrBox, received: bool, actor: Actor) -> None:
    """Mark a box by hand, for a label that cannot be scanned or a wrong scan."""
    _locked(box.order_id)
    if received == (box.received_at is not None):
        return
    _mark(box, actor if received else None)
    _audit(ENTITY_BOX, box.id, "RECEIVED" if received else "NOT_RECEIVED",
           {"tracking": box.tracking}, audit_who(actor))


def undo_box(box_id, actor: Actor) -> dict:
    """Take back a receipt this person made on this shift."""
    box = db.session.get(InvLrBox, box_id) if type(box_id) is int else None
    if box is not None:
        _locked(box.order_id)
    if box is None or box.received_at is None:
        raise InventoryError(NOT_RECEIVED)
    if (box.received_by_user_id, box.received_shift_id) != (actor.user_id, actor.shift_id):
        raise InventoryError(f"Not undone: {NOT_YOURS}")
    _mark(box, None)
    _audit(ENTITY_BOX, box.id, "UNDO", {"tracking": box.tracking}, audit_who(actor))
    return box_answer(box)


def count_words(here: int, total: int) -> str:
    if not total:
        return "no boxes yet"
    return f"{here} of {total} box{'' if total == 1 else 'es'} here"


def department_orders(event_id: int, department_id: int) -> list[InvLrOrder]:
    return (db.session.query(InvLrOrder).options(selectinload(InvLrOrder.boxes))
            .filter_by(event_cycle_id=event_id, department_id=department_id)
            .order_by(InvLrOrder.id).all())


def summary_lines(event_id: int, department_id: int | None = None) -> dict[int, list[str]]:
    """One line per order, by department, in a single query. One department if given."""
    query = (db.session.query(InvLrOrder.department_id, InvLrOrder.order_number,
                              func.count(InvLrBox.received_at), func.count(InvLrBox.id))
             .outerjoin(InvLrBox, InvLrBox.order_id == InvLrOrder.id)
             .filter(InvLrOrder.event_cycle_id == event_id)
             .group_by(InvLrOrder.id, InvLrOrder.department_id, InvLrOrder.order_number)
             .order_by(InvLrOrder.id))
    if department_id is not None:
        query = query.filter(InvLrOrder.department_id == department_id)
    lines: dict[int, list[str]] = defaultdict(list)
    for owner_id, number, here, total in query:
        lines[owner_id].append(f"LensRentals {number}: {count_words(here, total)}")
    return dict(lines)


def gear_rows(orders) -> list[list]:
    """CSV rows under GEAR_HEADER, one per piece. A box with no list still gets a row."""
    rows = []
    for order in orders:
        for box in order.boxes:
            start = [order.order_number, box.box_number, box.tracking,
                     local_iso(box.received_at) if box.received_at else ""]
            inside = [[p.level, p.name, p.number] for p in pieces(box)]
            rows.extend(start + piece for piece in inside or [["", "", ""]])
    return rows
