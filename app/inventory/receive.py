"""Receive owned assets: one scan pair makes an asset and queues its label.

Receiving records assets and never changes an item total or a stock count,
since only some of a group may be scanned. Nothing here commits.
"""
from __future__ import annotations

from uuid import uuid4

from app import db
from app.inventory import labels
from app.inventory.audit import ACTION_RECEIPT_UNDO, audit_who, has_unit_change, record_unit_change
from app.inventory.codes import normalize_code
from app.inventory.ledger import (
    Actor, InventoryError, add_unit, retire_received_unit,
)
from app.inventory.printing import (
    cancel_job, fields_for_unit, local_today, printer_for, printer_status,
    request_label, unit_job_type, unit_number,
)
from app.inventory.resolver import KIND_CONTAINER, resolve
from app.inventory.sign_in import SIGN_IN_CARD, is_card_code
from app.inventory.zpl import can_print_tag
from app.models import InvContainer, InvMovement, InvPrintJob, InvUnit, InvUnitIdentifier
from app.models.constants import (
    INV_ACTION_ADD, INV_CONDITION_RETIRED, INV_JOB_CLAIMED, INV_JOB_FAILED,
    INV_JOB_SENT, INV_IDENT_FESTOPS_LABEL, INV_CODE_ENTITY_UNIT,
    INV_IDENT_MAGFEST_TAG, INV_IDENT_SERIAL, INV_IDENT_VENDOR_TAG, INV_JOB_OWNED_UNIT,
    INV_JOB_QUEUED, INV_JOB_SOURCE_BATCH, INV_JOB_SOURCE_SCAN, INV_OWNERSHIP_RENTED,
)

# zpl._field cuts text at 64 characters, and a label must never print a cut serial.
MAX_SERIAL = 64
# Each asset takes several queries, and Heroku ends a request after 30 seconds.
MAX_BULK_ASSETS = 100
LABEL_SHAPED = "That is a label. Scan the asset tag, or tap Skip."
NOT_PRINTABLE = "This asset tag is too long or has characters a label cannot print."
SAME_CODE = "That is the same number as the asset tag. Scan the SERIAL."
NOTHING_TO_UNDO = "Only the last asset this scanner received can be undone."
LABEL_CANCELLED = "Label cancelled."
THROW_AWAY = "Throw that label away."


class AlreadyReceived(InventoryError):
    """An active unit already holds this tag, or this serial on the same item.

    `already` is the answer the scanner shows: the unit's number and id, and its item.
    """

    def __init__(self, unit: InvUnit):
        super().__init__("Already received")
        self.unit = unit
        self.already = {"code": unit_number(unit), "unit_id": unit.id,
                        "item_name": unit.item.item_name}


class RetiredTag(InventoryError):
    """The tag's last holder is a retired asset; only a lead may give it to another."""


def retired_tag_refusal(tag: str) -> str | None:
    """Return the refusal for an asset tag whose last holder was retired, else None.

    A retired asset usually still wears its sticker, so a free tag would create a
    second asset for the same gear. A receipt undone at the scanner leaves its tag
    free, because the volunteer receives it again under the right item.
    """
    normalized = normalize_code(tag)
    if not normalized:
        return None
    last = (db.session.query(InvUnitIdentifier.unit_id, InvUnitIdentifier.retired_at,
                             InvUnit.condition)
            .join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id)
            .filter(InvUnitIdentifier.kind == INV_IDENT_MAGFEST_TAG,
                    InvUnitIdentifier.normalized_value == normalized,
                    InvUnitIdentifier.retired_at.isnot(None))
            .order_by(InvUnitIdentifier.retired_at.desc(), InvUnitIdentifier.id.desc())
            .first())
    if last is None or last.condition != INV_CONDITION_RETIRED:
        return None
    # An undo older than this retirement was reversed by a lead; the later retirement counts.
    if has_unit_change(last.unit_id, ACTION_RECEIPT_UNDO, since=last.retired_at):
        return None
    return f"{normalized} belongs to a retired asset. Ask a lead."


def container_for_code(raw: str | None) -> InvContainer:
    """Return the active container a scanned code names, or refuse."""
    resolution = resolve(raw)
    if resolution.kind != KIND_CONTAINER:
        raise InventoryError(f"{resolution.code or 'That'} is not somewhere to put things. "
                             "Scan where it's going.")
    if not resolution.container.is_active:
        raise InventoryError(f"{resolution.code} is not in use.")
    return resolution.container


def _active_holder(kind: str, normalized: str, item=None) -> InvUnit | None:
    query = (db.session.query(InvUnit)
             .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id)
             .filter(InvUnitIdentifier.kind == kind,
                     InvUnitIdentifier.normalized_value == normalized,
                     InvUnitIdentifier.retired_at.is_(None),
                     InvUnit.condition != INV_CONDITION_RETIRED))
    if item is not None:
        query = query.filter(InvUnit.item_id == item.id)
    return query.order_by(InvUnit.id).first()


def _clean(value) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


def label_job(unit: InvUnit, actor: Actor, client_request_id, printed_date=None,
               fields=None) -> InvPrintJob:
    number = unit_number(unit)
    return request_label(
        unit_job_type(unit), number, fields or fields_for_unit(unit), actor,
        INV_JOB_SOURCE_SCAN, printed_date=printed_date or local_today(), unit=unit,
        client_request_id=client_request_id)


def label_answer(unit: InvUnit, job: InvPrintJob) -> dict:
    status = printer_status(job.printer)
    return {"code": unit_number(unit), "unit_id": unit.id, "job_id": job.id,
            "station_seen": status["station_seen"], "waiting": status["waiting"]}


def check_tag(tag: str) -> None:
    """Refuse a tag that is a sign-in card, label-shaped, unprintable, or already held.

    Reads only. The check route and receive_unit share it so both give the same answer.
    """
    if is_card_code(tag):
        raise InventoryError(SIGN_IN_CARD)
    if labels.is_label(tag):
        raise InventoryError(LABEL_SHAPED)
    if not can_print_tag(tag):
        raise InventoryError(NOT_PRINTABLE)
    held = _active_holder(INV_IDENT_MAGFEST_TAG, normalize_code(tag))
    if held is not None:
        raise AlreadyReceived(held)
    # Taking a rental's vendor tag as an asset tag would make a second asset for one piece.
    held = _active_holder(INV_IDENT_VENDOR_TAG, normalize_code(tag))
    if held is not None and held.ownership == INV_OWNERSHIP_RENTED:
        raise AlreadyReceived(held)
    refusal = retired_tag_refusal(tag)
    if refusal:
        raise RetiredTag(refusal)


def receive_unit(item, actor: Actor, tag=None, serial=None, container=None,
                 client_request_id=None, queue_label: bool = True) -> dict:
    """Create an owned unit from a tag and a serial, either of which may be missing.

    Every unit gets a new A code as its number; a scanned tag sits beside it. The
    label is queued in the same transaction. The caller rolls back on a refusal.

    Args:
        queue_label: False skips the label and the print route check. The Check
            station passes False because its finish queues the label, and a
            asset retired by that finish must get none.
    """
    tag, serial = _clean(tag), _clean(serial)
    if not item.is_serialized:
        raise InventoryError(
            f"{item.item_name} is counted stock; scan the item and enter a quantity.")
    if not item.is_active:
        raise InventoryError(f"{item.item_name} is not in use.")
    if container is not None and not container.is_active:
        raise InventoryError(f"{container.label_code} is not in use.")
    if tag and serial and normalize_code(tag) == normalize_code(serial):
        raise InventoryError(SAME_CODE)
    if tag:
        check_tag(tag)
    # A typed field skips the scan shell, so a card can arrive here as a serial.
    if serial and is_card_code(serial):
        raise InventoryError(SIGN_IN_CARD)
    if serial and len(serial) > MAX_SERIAL:
        raise InventoryError(f"That serial is longer than {MAX_SERIAL} characters.")
    if queue_label:
        # Checked before anything is created, so a missing route leaves no unit behind.
        printer_for(INV_JOB_OWNED_UNIT)
    if serial:
        held = _active_holder(INV_IDENT_SERIAL, normalize_code(serial), item)
        if held is not None:
            raise AlreadyReceived(held)
    # Minted before the unit exists: add_unit refuses a unit with no identifier and
    # no name, so the code goes in with the others and is bound once the unit has an id.
    new_code = labels.mint(labels.PREFIX_ASSET, 1)[0]
    identifiers = [(INV_IDENT_FESTOPS_LABEL, new_code)]
    if tag:
        identifiers.append((INV_IDENT_MAGFEST_TAG, tag))
    if serial:
        identifiers.append((INV_IDENT_SERIAL, serial))
    try:
        unit = add_unit(item, container, actor, identifiers)
    except InventoryError:
        # Two scanners can pass the checks above together; the unique index picks one.
        # The loser gets the same screen as a plain repeat.
        held = tag and _active_holder(INV_IDENT_MAGFEST_TAG, normalize_code(tag))
        held = held or (serial and _active_holder(INV_IDENT_SERIAL, normalize_code(serial), item))
        if held:
            raise AlreadyReceived(held) from None
        raise
    labels.bind(new_code, INV_CODE_ENTITY_UNIT, unit.id)
    if not queue_label:
        return {"code": unit_number(unit), "unit_id": unit.id}
    return label_answer(unit, label_job(unit, actor, client_request_id))


def receive_many(item, count, actor: Actor, printer=None) -> int:
    """Create `count` owned assets with no tag or serial and queue a label for each.

    For gear told apart only by its label, such as whiteboards. The labels are one
    batch, so scanner labels print ahead of them and the batch can be cancelled
    together. They go to the routed printer unless one is given. The caller rolls
    back on a refusal.
    """
    if type(count) is not int or not 1 <= count <= MAX_BULK_ASSETS:
        raise InventoryError(f"Add 1 to {MAX_BULK_ASSETS} assets at a time.")
    if item.needs_asset_tag:
        raise InventoryError(
            f"{item.item_name} needs an asset tag on each one. Add them at a Receive station.")
    printer = printer or printer_for(INV_JOB_OWNED_UNIT)
    batch_id = uuid4().hex
    for _ in range(count):
        received = receive_unit(item, actor, queue_label=False)
        unit = db.session.get(InvUnit, received["unit_id"])
        request_label(INV_JOB_OWNED_UNIT, received["code"], fields_for_unit(unit), actor,
                      INV_JOB_SOURCE_BATCH, printed_date=local_today(), unit=unit,
                      batch_id=batch_id, printer=printer)
    return count


def _last_received(actor: Actor) -> InvMovement | None:
    """The newest unit this actor created, in this shift when the actor has one."""
    query = db.session.query(InvMovement).filter(
        InvMovement.action == INV_ACTION_ADD, InvMovement.unit_id.isnot(None))
    if actor.shift_id is not None:
        query = query.filter(InvMovement.shift_id == actor.shift_id,
                             InvMovement.device_id == actor.device_id)
    else:
        query = query.filter(InvMovement.performed_by_user_id == actor.user_id,
                             InvMovement.shift_id.is_(None))
    return query.order_by(InvMovement.id.desc()).first()


def undo_receive(unit_id: int, actor: Actor) -> None:
    """Retire the unit this actor received last and cancel its label if still queued.

    The unit number is not reused. No movement, total or stock changes. A label
    already collected cannot be recalled; the caller tells the person to discard it.
    """
    last = _last_received(actor)
    if last is None or last.unit_id != unit_id:
        raise InventoryError(NOTHING_TO_UNDO)
    unit = (db.session.query(InvUnit).filter_by(id=unit_id)
            .with_for_update().populate_existing().one())
    if unit.condition == INV_CONDITION_RETIRED:
        raise InventoryError(NOTHING_TO_UNDO)
    jobs = (db.session.query(InvPrintJob).filter_by(unit_id=unit.id)
            .with_for_update().populate_existing().all())
    old_condition = unit.condition
    retire_received_unit(unit, actor)
    record_unit_change(unit.id, ACTION_RECEIPT_UNDO,
                       {"condition": {"old": old_condition, "new": INV_CONDITION_RETIRED}},
                       audit_who(actor))
    for job in jobs:
        if job.status == INV_JOB_QUEUED:
            cancel_job(job)


def undo_message(unit_id: int) -> str:
    """What to tell the person after an undo: the label was stopped, or it may exist.

    FAILED counts as printed; a claim that timed out may have reached the printer.
    Blank when no label was ever asked for, as with most rentals.
    """
    statuses = {status for (status,) in
                db.session.query(InvPrintJob.status).filter(InvPrintJob.unit_id == unit_id)}
    if not statuses:
        return ""
    collected = statuses & {INV_JOB_CLAIMED, INV_JOB_SENT, INV_JOB_FAILED}
    return THROW_AWAY if collected else LABEL_CANCELLED


def reprint_unit(unit_id, actor: Actor, client_request_id=None) -> dict:
    """Queue the unit's label again with the fields and date of its newest label.

    A rented asset may never have had a label, so it always prints as it is now.
    """
    unit = db.session.get(InvUnit, unit_id) if type(unit_id) is int else None
    if unit is None or unit.condition == INV_CONDITION_RETIRED:
        raise InventoryError("That asset is not in use, so it has no label to print.")
    if unit.ownership == INV_OWNERSHIP_RENTED:
        return label_answer(unit, label_job(unit, actor, client_request_id))
    previous = (db.session.query(InvPrintJob).filter_by(unit_id=unit.id)
                .order_by(InvPrintJob.id.desc()).first())
    job = label_job(
        unit, actor, client_request_id,
        printed_date=previous.printed_date if previous else None,
        fields=dict(previous.fields) if previous else None)
    return label_answer(unit, job)
