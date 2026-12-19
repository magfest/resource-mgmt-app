"""Fixes an inventory operator makes to a pick from the Picking page.

Each fix writes one InvPickEvent with who made it and the words of what changed.
A fix is not a pick scan: it does not turn a finished pick back to in progress,
because Complete and Partial are computed from what is picked. Nothing here commits.
"""
from __future__ import annotations

from app import db
from app.inventory.allocation import current_allocation, release
from app.inventory.checks import unit_phrase
from app.inventory.ledger import Actor, InventoryError, move_unit
from app.inventory.pick_labels import queue_tote_label
from app.models import InvPick, InvPickEntry, InvPickEvent, InvPickTote, InvPrintJob, InvUnit

GONE = "That was changed a moment ago. Check the page and try again."
OTHER_TOTE = "That tote is not on this order."


def pick_history(pick: InvPick) -> list[InvPickEvent]:
    """Return the pick's fixes, newest first."""
    return (db.session.query(InvPickEvent).filter_by(pick_id=pick.id)
            .order_by(InvPickEvent.id.desc()).all())


def _record(pick_id: int, action: str, summary: str, actor: Actor) -> None:
    db.session.add(InvPickEvent(pick_id=pick_id, action=action, summary=summary,
                                performed_by_user_id=actor.user_id))
    db.session.flush()


def _entry(entry_id: int) -> InvPickEntry:
    entry = (db.session.query(InvPickEntry).filter_by(id=entry_id)
             .with_for_update().populate_existing().first())
    if entry is None:
        raise InventoryError(GONE)
    return entry


def _tote(tote_id: int) -> InvPickTote:
    tote = db.session.get(InvPickTote, tote_id)
    if tote is None:
        raise InventoryError(GONE)
    return tote


def _locked_unit(entry: InvPickEntry) -> InvUnit:
    return (db.session.query(InvUnit).filter_by(id=entry.unit_id)
            .with_for_update().populate_existing().one())


def entry_words(entry: InvPickEntry) -> str:
    """Name an entry in a sentence: its asset, or its amount and item."""
    if entry.unit_id is not None:
        return unit_phrase(entry.unit)
    return f"{entry.quantity} {entry.item.item_name}"


def reduce_entry(entry_id: int, quantity: int, actor: Actor) -> str:
    """Lower a counted entry's amount; the shortfall shows on the shopping list again.

    Raises:
        InventoryError: The entry is an asset, is gone, or the amount is not lower.
    """
    entry = _entry(entry_id)
    if entry.unit_id is not None:
        raise InventoryError("An asset is one item. Remove it instead.")
    if entry.quantity == 1:
        raise InventoryError("Only 1 is picked. Remove it instead.")
    if not 1 <= quantity < entry.quantity:
        raise InventoryError(f"Enter a number from 1 to {entry.quantity - 1}.")
    summary = (f"{entry.item.item_name} in {entry.tote.container.label_code}: "
               f"{entry.quantity} → {quantity}.")
    entry.quantity = quantity
    _record(entry.pick_id, "REDUCE", summary, actor)
    return summary


def remove_entry(entry_id: int, actor: Actor) -> str:
    """Delete an entry. An asset loses a reservation picking made and stays where it is.

    A reservation that has since moved to another line is left alone; it no
    longer belongs to this pick.
    """
    entry = _entry(entry_id)
    tote_code = entry.tote.container.label_code
    summary = f"Removed {entry_words(entry)} from {tote_code}."
    message = summary
    if entry.unit_id is not None:
        unit = _locked_unit(entry)
        held = current_allocation(unit.id) if entry.allocation_created else None
        if held is not None and held.work_line_id == entry.work_line_id:
            release(unit, actor.user_id or entry.performed_by_user_id)
        message += " Its location is unchanged."
    pick_id = entry.pick_id
    db.session.delete(entry)
    _record(pick_id, "REMOVE_ENTRY", summary, actor)
    return message


def move_entry(entry_id: int, tote_id: int, actor: Actor) -> str:
    """Move an entry, and its asset, to another tote on the same order.

    Raises:
        InventoryError: The tote is on another order or is the entry's own tote.
    """
    entry = _entry(entry_id)
    target = _tote(tote_id)
    if target.pick_id != entry.pick_id:
        raise InventoryError(OTHER_TOTE)
    source = entry.tote.container.label_code
    if target.id == entry.tote_id:
        raise InventoryError(f"It is already in {source}.")
    if entry.unit_id is not None:
        unit = _locked_unit(entry)
        if unit.current_container_id != target.container_id:
            move_unit(unit, target.container, actor)
    summary = f"Moved {entry_words(entry)} from {source} to {target.container.label_code}."
    entry.tote_id = target.id
    _record(entry.pick_id, "MOVE_ENTRY", summary, actor)
    return summary


def remove_tote(tote_id: int, actor: Actor) -> str:
    """Take an empty tote off its order, which frees it for another order this event.

    Raises:
        InventoryError: The tote still holds entries.
    """
    tote = _tote(tote_id)
    code = tote.container.label_code
    if db.session.query(InvPickEntry.id).filter_by(tote_id=tote.id).first() is not None:
        raise InventoryError(f"{code} still holds picked items. Move or remove them first.")
    pick_id = tote.pick_id
    db.session.delete(tote)
    summary = f"Removed tote {code} from the order."
    _record(pick_id, "REMOVE_TOTE", summary, actor)
    return summary


def reprint_tote(tote_id: int, actor: Actor, client_request_id: str) -> str:
    """Queue one tote label. A repeated request id queues and records nothing more."""
    tote = _tote(tote_id)
    code = tote.container.label_code
    repeat = db.session.query(InvPrintJob.id).filter_by(
        client_request_id=client_request_id).first() is not None
    queue_tote_label(tote.pick, tote, actor, client_request_id)
    if not repeat:
        _record(tote.pick_id, "REPRINT_TOTE", f"Reprinted the label for {code}.", actor)
    return f"Label for {code} queued."
