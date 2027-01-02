"""Pick station rules: open an order, add totes, and fill its lines by scan.

The scanner page holds only the open order's code and the active tote's code,
and sends both with each scan. Counted items never touch stock; an asset moves
into its tote and is reserved to the line it fills. Every function returns the
JSON answer without `ok`, refuses with InventoryError, and never commits. An answer that wrote a pick entry carries `undo_name`, the
words the Undo button shows; one that added a tote carries `added`.
"""
from __future__ import annotations

from sqlalchemy.exc import IntegrityError

from app import db
from app.inventory.allocation import allocate_picked, current_allocation, line_lock_query
from app.inventory.cards import default_event
from app.inventory.checks import unit_code, unit_phrase
from app.inventory.codes import normalize_code
from app.inventory import labels
from app.inventory.demand import asset_warning
from app.inventory.last_check import latest_check_rows
from app.inventory.lensrentals import summary_lines
from app.inventory.ledger import Actor, InventoryError, move_unit, savepoint
from app.inventory.moves import NOTHING_ATTACHED, TWO_ASSETS, WHOLE_QUANTITY
from app.inventory.pick_labels import finish_pick
from app.inventory.picking import (
    LINE_ASSET, LINE_PLACEHOLDER, NOT_PICKED_KINDS, PICK_COMPLETE, PICK_IN_PROGRESS,
    PICK_NEEDS_TAGGING, PICK_PARTIAL, RIDES_ON, PickLine,
    mark_written, pick_for, pick_lines, pick_state, pickable_order, printers_main_order,
)
from app.inventory.resolver import (
    KIND_AMBIGUOUS, KIND_CONTAINER, KIND_ITEM, KIND_UNIT, KIND_UNUSED, resolve,
)
from app.models import (
    InvContainer, InvDevice, InvPick, InvPickEntry, InvPickTote, InvUnit, SupplyItem, WorkLine,
)
from app.models.constants import INV_CONDITION_IN_SERVICE, INV_PREP_FAILED_CHECK

SCAN_ORDER_FIRST = "Scan an order first."
SCAN_ORDER_OR_TOTE = "Scan an order or tote first."
SCAN_ASSET_TAG = "Scan the asset tag."
LEADS_RESERVE = "Ask a lead to reserve these first."
UNKNOWN_SCAN = "Not an order, tote, item or asset tag."
MAKER_BARCODE = "That's the maker's barcode. Scan the Q label."
TWO_ITEMS = "Two items share that barcode. Ask a Supply admin."
TOTE_RACE = "Someone added that tote just now. Scan it again."
# Counts over 5 open the pad empty, so the picker types what they counted; small counts keep
# the one-tap OK, which is where the speed is.
PREFILL_UP_TO = 5


def _find_pick(code: str | None) -> InvPick | None:
    code = normalize_code(code)
    if not code:
        return None
    return db.session.query(InvPick).filter_by(code=code).order_by(InvPick.id.desc()).first()


def _checked(pick: InvPick) -> InvPick:
    """Return the pick when its order can still be picked; refuse a reopened or closed order."""
    if pick.work_item_id is not None:
        pickable_order(pick.work_item.public_id)
    else:
        main = printers_main_order(pick.event_cycle_id, pick.department_id)
        if main is not None:
            raise InventoryError(RIDES_ON.format(public_id=main.public_id))
    return pick


def _order_from_code(code: str | None) -> InvPick | None:
    """Return the pick a kickoff label names, creating it for a finalized order with none."""
    pick = _find_pick(code)
    if pick is not None:
        return _checked(pick)
    work_item = pickable_order(code)
    return pick_for(work_item) if work_item is not None else None


def _lines(pick: InvPick) -> list[PickLine]:
    return pick_lines(pick)


def _picked_unit_ids(pick: InvPick) -> set[int]:
    rows = (db.session.query(InvPickEntry.unit_id)
            .filter(InvPickEntry.pick_id == pick.id, InvPickEntry.unit_id.isnot(None)).all())
    return {unit_id for (unit_id,) in rows}


def _still_to_take(line: PickLine, picked_ids: set[int]) -> list[InvUnit]:
    # A reservation a pick created belongs to a picked unit, so only a lead's reservations remain.
    return [unit for unit in line.reserved if unit.id not in picked_ids]


def order_payload(pick: InvPick) -> dict:
    """Return the open order as the station draws it.

    The pickup time is left out: the team lead sets the picking order, not the picker.
    """
    lines = _lines(pick)
    picked_ids = _picked_unit_ids(pick)
    return {
        "public_id": pick.code,
        "department": pick.department.name,
        "state": pick_state(pick, lines),
        "lines": [{"words": line.words, "needed": line.needed, "picked": line.picked,
                   "kind": line.kind, "techops": line.service_type_id is not None,
                   "take": [code for code in (unit_code(unit) for unit in
                                              _still_to_take(line, picked_ids)) if code],
                   "untagged": line.untagged, "category": line.category}
                  for line in lines],
        # Boxes to hand over with the order. Information only: never picked, never short.
        "lensrentals": summary_lines(pick.event_cycle_id, pick.department_id)
                       .get(pick.department_id, []),
    }


def _answer(pick: InvPick, tote_code: str | None, message: str, **extra) -> dict:
    return {"message": message, "order": order_payload(pick), "tote": tote_code, **extra}


def _active_tote(pick: InvPick, tote_code: str | None) -> InvPickTote | None:
    code = normalize_code(tote_code)
    if not code:
        return None
    return (db.session.query(InvPickTote)
            .join(InvContainer, InvContainer.id == InvPickTote.container_id)
            .filter(InvPickTote.pick_id == pick.id, InvContainer.label_code == code)
            .first())


def _not_on() -> InventoryError:
    # The header already shows the order code, so the refusal spends its words on the remedy.
    return InventoryError("Not on this order. Put it back.")


def _looks_like_upc(code: str | None) -> bool:
    """True for a bare UPC, EAN or GTIN, with or without its check digit: 7, 8 or 11 to 14 digits.

    A CT60 drops the check digit, so a UPC-A arrives as 11 digits and an EAN-8 as 7.
    """
    code = (code or "").strip()
    return code.isdigit() and len(code) in (7, 8, 11, 12, 13, 14)


def _still_open(pick: InvPick) -> bool:
    """True while someone has picked into the order and not finished it since."""
    return pick_state(pick, _lines(pick)) == PICK_IN_PROGRESS


def _destination(code: str) -> str:
    """Label where picked things go; a pallet or bin may take the place of a tote."""
    return f"Destination Loc: {code}."


def _switched(new: InvPick, old: InvPick | None, tote_part: str) -> str:
    """Name the order left open when a scan moves the page to another order."""
    if old is None or old.id == new.id or not _still_open(old):
        parts = ["Order open.", tote_part]
    else:
        parts = [f"Switched to {new.code}.", tote_part, f"{old.code} is still open."]
    return " ".join(part for part in parts if part)


def _need_tote(pick: InvPick | None, tote_code: str | None) -> InvPickTote:
    if pick is None:
        raise InventoryError(SCAN_ORDER_OR_TOTE)
    _checked(pick)
    tote = _active_tote(pick, tote_code)
    if tote is None:
        raise InventoryError(f"{pick.code} is open. Scan a tote for it.")
    return tote


def _full(line: PickLine) -> InventoryError:
    if line.needed == 1:
        return InventoryError(f"{line.words} is already picked. Put this one back.")
    return InventoryError(f"All {line.needed} {line.words} are picked. Put this one back.")


def _at_pickup(line: PickLine) -> InventoryError:
    if line.kind == LINE_PLACEHOLDER:
        return InventoryError(f"{line.words} is not picked here.")
    return InventoryError(f"{line.words} is taken at pickup.")


def _only_tote(pick: InvPick) -> InvPickTote | None:
    totes = db.session.query(InvPickTote).filter_by(pick_id=pick.id).limit(2).all()
    return totes[0] if len(totes) == 1 else None


def _opened(pick: InvPick, pick_code: str | None, tote_code: str | None) -> dict:
    # The open order's own label keeps its active tote; any other order with one tote gets it.
    previous = _find_pick(pick_code)
    tote = _active_tote(pick, tote_code) if previous is pick else _only_tote(pick)
    if tote is None:
        # The scanner heading already says "Scan a tote." whenever no tote is active.
        return _answer(pick, None, _switched(pick, previous, ""))
    code = tote.container.label_code
    return _answer(pick, code, _switched(pick, previous, _destination(code)))


def _tote_scan(container: InvContainer, pick: InvPick | None, actor: Actor) -> dict:
    code = container.label_code
    if not container.is_active:
        raise InventoryError(f"{code} is inactive.")
    if container.kind.is_fixed:
        raise InventoryError(f"{code} is a {container.kind.name.lower()}, not a tote.")
    if pick is None:
        # A tote serves one order per event, so only its row for the inventory event counts.
        row = (db.session.query(InvPickTote).filter_by(container_id=container.id)
               .order_by(InvPickTote.id.desc()).first())
        event = default_event()
        if row is None or (event is not None and row.event_cycle_id != event.id):
            raise InventoryError(SCAN_ORDER_FIRST)
        owner = _checked(row.pick)
        return _answer(owner, code, f"Order open. {_destination(code)}")
    row = (db.session.query(InvPickTote)
           .filter_by(event_cycle_id=pick.event_cycle_id, container_id=container.id).first())
    if row is not None and row.pick_id != pick.id:
        owner = _checked(row.pick)
        message = f"Switched to {owner.code}. {_destination(code)}"
        if _still_open(pick):
            message += f" {pick.code} is still open."
        return _answer(owner, code, message)
    _checked(pick)
    if row is not None:
        return _answer(pick, code, _destination(code))
    try:
        with savepoint():
            db.session.add(InvPickTote(pick_id=pick.id, container_id=container.id,
                                       event_cycle_id=pick.event_cycle_id,
                                       added_by_user_id=actor.user_id))
            db.session.flush()
    except IntegrityError as exc:
        raise InventoryError(TOTE_RACE) from exc
    mark_written(pick)
    return _answer(pick, code, f"{code} added to this order.", added=True)


def _item_scan(item: SupplyItem, pick: InvPick | None, tote_code: str | None) -> dict:
    tote = _need_tote(pick, tote_code)
    if item.is_serialized:
        raise InventoryError(SCAN_ASSET_TAG)
    matches = [line for line in _lines(pick) if line.item is not None and line.item.id == item.id]
    if not matches:
        raise _not_on()
    line = next((line for line in matches if line.short), matches[0])
    if line.kind in NOT_PICKED_KINDS:
        raise _at_pickup(line)
    if not line.short:
        raise _full(line)
    code = tote.container.label_code
    return _answer(pick, code, f"How many {line.words} with {code}?",
                   prompt={"work_line_id": line.work_line_id, "item": line.words,
                           "needed": line.needed, "picked": line.picked,
                           "remaining": line.short,
                           "start": line.short if line.short <= PREFILL_UP_TO else None})


def pick_counted(pick_code: str, tote_code: str, work_line_id: int, quantity: int,
                 actor: Actor) -> dict:
    """Record `quantity` of a counted line put into the active tote. Stock is never touched.

    Raises:
        InventoryError: No order or tote, the line is not a counted line of this
            order, or the quantity is below 1 or above what remains.
    """
    pick = _find_pick(pick_code)
    tote = _need_tote(pick, tote_code)
    remember_open(actor, pick, tote_code)
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise InventoryError(WHOLE_QUANTITY)
    # The line lock keeps two scanners from each taking the same remainder.
    line_lock_query(work_line_id).one_or_none()
    line = next((line for line in _lines(pick) if line.work_line_id == work_line_id), None)
    if line is None:
        raise _not_on()
    if line.kind in NOT_PICKED_KINDS:
        raise _at_pickup(line)
    if line.kind == LINE_ASSET:
        raise InventoryError(SCAN_ASSET_TAG)
    if not line.short:
        raise _full(line)
    if quantity > line.short:
        raise InventoryError(over_remaining(line.short))
    db.session.add(InvPickEntry(
        pick_id=pick.id, tote_id=tote.id, work_line_id=line.work_line_id,
        item_id=line.item.id, quantity=quantity, performed_by_user_id=actor.user_id,
        shift_id=actor.shift_id, device_id=actor.device_id))
    mark_written(pick)
    db.session.flush()
    code = tote.container.label_code
    return _answer(pick, code, f"{quantity} {line.words} into {code}. "
                               f"{line.picked + quantity} of {line.needed} picked.",
                   undo_name=f"{quantity} {line.words}")


def over_remaining(left: int) -> str:
    """Refuse a count above what the line still needs; the station builds the same words.

    "left" is avoided: pickers read it as stock on hand, which the inventory cannot tell.
    """
    return f"Only {left} more needed. Take the extras out."


def _failed_check(unit: InvUnit) -> bool:
    # A check describes the unit, not one event, so a failure stands until a later check passes.
    row = latest_check_rows([unit.id]).get(unit.id)
    return row is not None and row.status == INV_PREP_FAILED_CHECK


def _picked_on(unit: InvUnit, event_cycle_id: int) -> InventoryError | None:
    row = (db.session.query(InvPick.code, InvContainer.label_code)
           .select_from(InvPickEntry)
           .join(InvPick, InvPick.id == InvPickEntry.pick_id)
           .join(InvPickTote, InvPickTote.id == InvPickEntry.tote_id)
           .join(InvContainer, InvContainer.id == InvPickTote.container_id)
           .filter(InvPickEntry.unit_id == unit.id, InvPick.event_cycle_id == event_cycle_id)
           .first())
    if row is None:
        return None
    return InventoryError(f"{unit_phrase(unit)} is already picked for {row[0]} in {row[1]}.")


def _holder(work_line_id: int | None, department_name: str) -> str:
    line = db.session.get(WorkLine, work_line_id) if work_line_id is not None else None
    return line.work_item.public_id if line is not None else department_name


def _unreserved_line(lines: list[PickLine], picked_ids: set[int]) -> PickLine:
    """Return the line an unreserved asset fills; a lead's reserved assets keep their slots."""
    for line in lines:
        if line.short - len(_still_to_take(line, picked_ids)) > 0:
            if line.leads_reserve:
                raise InventoryError(LEADS_RESERVE)
            return line
    for line in lines:
        waiting = _still_to_take(line, picked_ids)
        if waiting:
            raise InventoryError(f"Not this one: take {unit_phrase(waiting[0])}")
    raise _full(lines[0])


def _unit_scan(unit: InvUnit, pick: InvPick | None, tote_code: str | None,
               actor: Actor) -> dict:
    tote = _need_tote(pick, tote_code)
    matches = [line for line in _lines(pick) if line.fills(unit)]
    if matches and all(line.kind in NOT_PICKED_KINDS for line in matches):
        raise _at_pickup(matches[0])
    line_ids = sorted(line.work_line_id for line in matches if line.kind == LINE_ASSET)
    if not line_ids:
        raise _not_on()
    # Lines first, in id order, then the unit: the order the allocation rules lock in.
    for line_id in line_ids:
        line_lock_query(line_id).one_or_none()
    (db.session.query(InvUnit).filter_by(id=unit.id)
     .with_for_update().populate_existing().one())
    if unit.condition != INV_CONDITION_IN_SERVICE:
        raise InventoryError(f"{asset_warning(unit)}.")
    if _failed_check(unit):
        raise InventoryError(f"Failed its check: {unit_phrase(unit)}. Take another.")
    already = _picked_on(unit, pick.event_cycle_id)
    if already is not None:
        raise already
    lines = [line for line in _lines(pick) if line.work_line_id in line_ids]
    picked_ids = _picked_unit_ids(pick)
    held = current_allocation(unit.id)
    if held is not None:
        line = next((line for line in lines if line.work_line_id == held.work_line_id), None)
        if line is None:
            raise InventoryError(f"{unit_phrase(unit)} is reserved for "
                                 f"{_holder(held.work_line_id, held.department.name)}.")
        if not line.short:
            raise _full(line)
        created = False
    else:
        line = _unreserved_line(lines, picked_ids)
        allocate_picked(unit, line.work_line_id, actor.user_id)
        created = True
    from_id = unit.current_container_id
    if from_id != tote.container_id:
        move_unit(unit, tote.container, actor)
    db.session.add(InvPickEntry(
        pick_id=pick.id, tote_id=tote.id, work_line_id=line.work_line_id,
        item_id=unit.item_id, unit_id=unit.id, quantity=1, from_container_id=from_id,
        allocation_created=created, performed_by_user_id=actor.user_id,
        shift_id=actor.shift_id, device_id=actor.device_id))
    mark_written(pick)
    db.session.flush()
    code = tote.container.label_code
    return _answer(pick, code, f"{line.words} {unit_phrase(unit)} into {code}. "
                               f"{line.picked + 1} of {line.needed} picked.",
                   undo_name=unit_phrase(unit))


def pick_finish(pick_code: str | None, actor: Actor, confirm_empty: bool = False) -> dict:
    """Record Finish picking on the open order and queue the tote labels it needs.

    With nothing picked it answers a `confirm` question instead, until `confirm_empty`.

    Raises:
        InventoryError: No order is open, the order was reopened, or no 4x6 printer is routed.
    """
    pick = _find_pick(pick_code)
    if pick is None:
        raise InventoryError(SCAN_ORDER_FIRST)
    _checked(pick)
    answer = finish_pick(pick, actor, confirm_empty)
    if "confirm" not in answer:
        remember_open(actor, None, None)
    return {**answer, "order": order_payload(pick), "tote": None}


def pick_scan(code: str | None, pick_code: str | None, tote_code: str | None,
              actor: Actor) -> dict:
    """Answer one scan on the Pick station.

    An order code is matched before the resolver, so a kickoff label always
    switches orders. `pick_code` and `tote_code` are the page's open order and
    active tote.

    Raises:
        InventoryError: The scan is refused; nothing was written.
    """
    answer = _scan(code, pick_code, tote_code, actor)
    opened = answer["order"]
    remember_open(actor, _find_pick(opened["public_id"]) if opened else None, answer["tote"])
    return answer


def _scan(code: str | None, pick_code: str | None, tote_code: str | None,
          actor: Actor) -> dict:
    opened = _order_from_code(code)
    if opened is not None:
        return _opened(opened, pick_code, tote_code)
    pick = _find_pick(pick_code)
    resolution = resolve(code)
    answer = _resolved(resolution, code, pick, tote_code, actor)
    note = labels.relabel_note(resolution)
    if note:
        answer["message"] = f"{answer['message']} {note}"
    return answer


def _asked_for(units, pick: InvPick | None) -> list[InvUnit]:
    """The units that fill a line of the open order. Two vendors can share a tag number."""
    if pick is None:
        return []
    lines = _lines(pick)
    return [unit for unit in units if any(line.fills(unit) for line in lines)]


def _resolved(resolution, code: str | None, pick: InvPick | None, tote_code: str | None,
              actor: Actor) -> dict:
    if resolution.kind == KIND_CONTAINER:
        return _tote_scan(resolution.container, pick, actor)
    if resolution.kind == KIND_UNIT:
        return _unit_scan(resolution.unit, pick, tote_code, actor)
    if resolution.kind == KIND_ITEM:
        item = resolution.item
        # The resolver reaches an item by its Q code or by its maker barcode; only the
        # Q label is picked, so a box's barcode never stands in for a counted line.
        if not item.is_serialized and resolution.code != item.label_code:
            raise InventoryError(MAKER_BARCODE)
        return _item_scan(item, pick, tote_code)
    if resolution.kind == KIND_AMBIGUOUS:
        if all(isinstance(c, InvUnit) for c in resolution.candidates):
            wanted = _asked_for(resolution.candidates, pick)
            if len(wanted) == 1:
                return _unit_scan(wanted[0], pick, tote_code, actor)
            raise InventoryError(TWO_ASSETS)
        raise InventoryError(TWO_ITEMS)
    if resolution.kind == KIND_UNUSED:
        raise InventoryError(NOTHING_ATTACHED)
    if resolution.refusal:
        raise InventoryError(resolution.refusal)
    if _looks_like_upc(code):
        raise InventoryError(MAKER_BARCODE)
    raise InventoryError(UNKNOWN_SCAN)


def _device(actor: Actor) -> InvDevice | None:
    return db.session.get(InvDevice, actor.device_id) if actor.device_id is not None else None


def remember_open(actor: Actor, pick: InvPick | None, tote_code: str | None) -> None:
    """Record the scanner's open order and active tote, and who is picking it."""
    device = _device(actor)
    if device is None:
        return
    tote = _active_tote(pick, tote_code) if pick is not None else None
    device.pick_id = pick.id if pick is not None else None
    device.pick_tote_id = tote.id if tote is not None else None
    device.pick_user_id = actor.user_id if pick is not None else None


def pick_resume(actor: Actor) -> dict:
    """Return the scanner's open order to the person who left it, after a timeout or a switch.

    Anyone else is told which order is open but not given it; scanning its tote
    opens it the usual way. A finished, reopened, closed or deleted order is
    forgotten.
    """
    nothing = {"order": None, "tote": None, "message": None}
    device = _device(actor)
    pick = db.session.get(InvPick, device.pick_id) if device and device.pick_id else None
    if pick is None:
        if device is not None:
            remember_open(actor, None, None)
        return nothing
    try:
        _checked(pick)
    except InventoryError:
        remember_open(actor, None, None)
        return nothing
    if pick_state(pick, _lines(pick)) in (PICK_PARTIAL, PICK_COMPLETE, PICK_NEEDS_TAGGING):
        remember_open(actor, None, None)
        return nothing
    if device.pick_user_id != actor.user_id:
        return {**nothing, "message": f"{pick.code} is open. Scan its tote to continue."}
    # Looked up by id and owner, so a tote removed from the order never comes back,
    # even where SQLite does not apply ON DELETE SET NULL.
    tote = db.session.get(InvPickTote, device.pick_tote_id) if device.pick_tote_id else None
    if tote is None or tote.pick_id != pick.id:
        device.pick_tote_id = None
        return _answer(pick, None, f"Back on {pick.code}.")
    code = tote.container.label_code
    return _answer(pick, code, f"Back on {pick.code}. {_destination(code)}")
