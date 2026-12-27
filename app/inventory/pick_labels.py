"""Queue pick labels: kickoff labels for orders, and tote labels at Finish.

Kickoff labels never print on finalize. A Supply admin prints them in bulk from
the Picking page, or reprints one. Nothing in this module commits.
"""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from app import db
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_zpl import can_encode
from app.inventory.picking import (
    LINE_AT_PICKUP, NOT_PICKED_KINDS, RIDES_ON, PickLine, line_room, open_orders, order_lines,
    pick_for, pick_lines, pick_state, printer_lines, printer_only_pick_for, printers_main_order,
)
from app.inventory.printing import is_sheet, printer_for, printer_status, request_label
from app.models import (
    Department, EventCycle, InvPick, InvPickEntry, InvPickTote, InvPrinter, InvPrintJob,
    SupplyOrderDetail, TechOpsLineDetail, WorkItem, WorkLine, WorkPortfolio, WorkType,
)
from app.models.constants import (
    INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE, INV_JOB_SOURCE_BATCH, INV_JOB_SOURCE_SCAN, WORK_ITEM_STATUS_FINALIZED,
)

NO_ROOM = "No room"
PICK_NEEDS_SHEET = "Pick labels print on a 4x6 printer. Pick a 4x6 printer."
NOT_PICKABLE = "Only a finalized order that is not closed can be picked."
NOTHING_PICKED = "Nothing picked. Finish anyway?"


def _sheet_printer(job_type: str) -> InvPrinter:
    printer = printer_for(job_type)
    if not is_sheet(printer):
        raise InventoryError(PICK_NEEDS_SHEET)
    return printer


def _require_code(code: str) -> None:
    if not can_encode(code):
        raise InventoryError(f"{code} cannot print as a QR code. Ask an inventory admin.")


def kickoff_fields(work_item: WorkItem, lines: list[PickLine]) -> dict:
    """Return what a kickoff label prints. Counts leave out at-pickup and placeholder lines."""
    portfolio = db.session.get(WorkPortfolio, work_item.portfolio_id)
    detail = db.session.get(SupplyOrderDetail, work_item.id)
    supply = [line for line in lines if line.service_type_id is None]
    to_pick = [line for line in supply if line.kind not in NOT_PICKED_KINDS]
    return {
        "event": portfolio.event_cycle.code,
        "department": portfolio.department.name,
        "public_id": work_item.public_id,
        "pickup": detail.pickup_time if detail else None,
        "line_count": len(to_pick),
        "item_count": sum(line.needed for line in to_pick),
        "at_pickup_count": sum(1 for line in supply if line.kind == LINE_AT_PICKUP),
        "printer_count": sum(line.needed for line in lines if line.service_type_id is not None),
    }


def _unprinted_orders(event: EventCycle) -> list[WorkItem]:
    """Finalized, open Supply orders of the event with no kickoff label, in working order."""
    return [order.work_item for order in open_orders(event)
            if order.pick is None or order.pick.kickoff_printed_at is None]


def kickoff_count(event: EventCycle) -> int:
    """How many labels Print kickoff labels would queue now."""
    return len(_unprinted_orders(event))


def _queue_kickoff(work_item: WorkItem, actor: Actor, printer: InvPrinter, source: str,
                   client_request_id: str, batch_id: str | None = None) -> InvPrintJob:
    _require_code(work_item.public_id)
    pick = pick_for(work_item)
    fields = kickoff_fields(work_item, order_lines(work_item, pick))
    job = request_label(INV_JOB_PICK_ORDER, work_item.public_id, fields, actor, source,
                        batch_id=batch_id, client_request_id=client_request_id,
                        printer=printer)
    pick.kickoff_printed_at = pick.kickoff_printed_at or datetime.utcnow()
    return job


def print_kickoff_labels(event: EventCycle, actor: Actor) -> int:
    """Queue a kickoff label for each order that has none, as one batch; return how many.

    Each order's request id is fixed, so a second press before the first commits
    queues nothing twice.
    """
    orders = _unprinted_orders(event)
    if not orders:
        return 0
    printer = _sheet_printer(INV_JOB_PICK_ORDER)
    batch_id = uuid4().hex
    for work_item in orders:
        _queue_kickoff(work_item, actor, printer, INV_JOB_SOURCE_BATCH,
                       f"kickoff-{work_item.id}-first", batch_id)
    return len(orders)


def reprint_kickoff(work_item: WorkItem, actor: Actor, client_request_id: str) -> InvPrintJob:
    """Queue one kickoff label for an order in any pick state.

    Raises:
        InventoryError: The order is not finalized or is closed, or no 4x6 printer is routed.
    """
    detail = db.session.get(SupplyOrderDetail, work_item.id)
    if work_item.status != WORK_ITEM_STATUS_FINALIZED or (
            detail is not None and detail.closed_at is not None):
        raise InventoryError(NOT_PICKABLE)
    printer = _sheet_printer(INV_JOB_PICK_ORDER)
    return _queue_kickoff(work_item, actor, printer, INV_JOB_SOURCE_SCAN, client_request_id)


def print_printer_only(event: EventCycle, department: Department, actor: Actor,
                       client_request_id: str) -> InvPrintJob:
    """Queue a printer-only kickoff label, creating the department's printer-only pick.

    Raises:
        InventoryError: The printers ride on a main order, the department has no
            approved printers, or no 4x6 printer is routed.
    """
    main = printers_main_order(event.id, department.id)
    if main is not None:
        raise InventoryError(RIDES_ON.format(public_id=main.public_id))
    lines = printer_lines(event.id, department.id)
    if not lines:
        raise InventoryError(f"{department.name} has no approved printers.")
    pick = printer_only_pick_for(event, department)
    _require_code(pick.code)
    printer = _sheet_printer(INV_JOB_PICK_ORDER)
    fields = {"event": event.code, "department": department.name, "public_id": pick.code,
              "pickup": None, "line_count": 0, "item_count": 0, "at_pickup_count": 0,
              "printer_count": sum(line.needed for line in lines), "printers_only": True}
    job = request_label(INV_JOB_PICK_ORDER, pick.code, fields, actor, INV_JOB_SOURCE_SCAN,
                        client_request_id=client_request_id, printer=printer)
    pick.kickoff_printed_at = pick.kickoff_printed_at or datetime.utcnow()
    return job


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def printer_rooms(tote: InvPickTote) -> list[str]:
    """Return the room of each printer picked into this tote, in pick order.

    The room is read live from the TechOps line, so a room change after the
    label printed makes Finish print the tote again.
    """
    lines = (db.session.query(WorkLine)
             .join(InvPickEntry, InvPickEntry.work_line_id == WorkLine.id)
             .join(TechOpsLineDetail, TechOpsLineDetail.work_line_id == WorkLine.id)
             .filter(InvPickEntry.tote_id == tote.id)
             .order_by(InvPickEntry.id).all())
    return [line_room(line) or NO_ROOM for line in lines]


def tote_fields(pick: InvPick, tote: InvPickTote) -> dict:
    """Return what a tote label prints. It names no contents and no tote count."""
    detail = db.session.get(SupplyOrderDetail, pick.work_item_id) if pick.work_item_id else None
    return {
        "department": pick.department.name,
        "pickup": detail.pickup_time if detail else None,
        "tote_code": tote.container.label_code,
        "public_id": pick.code,
        "printer_rooms": printer_rooms(tote),
    }


def queue_tote_label(pick: InvPick, tote: InvPickTote, actor: Actor, client_request_id: str,
                     printer: InvPrinter | None = None,
                     rooms: list[str] | None = None) -> InvPrintJob:
    """Queue one tote label and record the rooms it prints.

    Raises:
        InventoryError: The tote's code cannot print, or no 4x6 printer is routed.
    """
    code = tote.container.label_code
    _require_code(code)
    printer = printer or _sheet_printer(INV_JOB_PICK_TOTE)
    rooms = printer_rooms(tote) if rooms is None else rooms
    job = request_label(INV_JOB_PICK_TOTE, code, tote_fields(pick, tote), actor,
                        INV_JOB_SOURCE_SCAN, client_request_id=client_request_id,
                        printer=printer)
    tote.label_printed_at, tote.label_rooms = datetime.utcnow(), rooms
    return job


def finish_pick(pick: InvPick, actor: Actor, confirm_empty: bool = False) -> dict:
    """Record a finish and queue a label for each tote that needs one.

    A tote needs a label when it holds something and has no label for this pick,
    or when its printer rooms changed since its label printed. A label shows
    neither contents nor a tote count, so other labels stay valid. With lines
    short and nothing picked, it asks first and writes nothing.
    """
    lines = pick_lines(pick)
    filled = {tote_id for (tote_id,) in db.session.query(InvPickEntry.tote_id)
              .filter(InvPickEntry.pick_id == pick.id).distinct()}
    if not filled and not confirm_empty and any(line.short for line in lines):
        return {"confirm": NOTHING_PICKED}
    now = datetime.utcnow()
    pick.finished_at = now
    totes = (db.session.query(InvPickTote)
             .filter(InvPickTote.pick_id == pick.id, InvPickTote.id.in_(filled))
             .order_by(InvPickTote.id).all()) if filled else []
    due = []
    for tote in totes:
        rooms = printer_rooms(tote)
        if tote.label_printed_at is None or (tote.label_rooms or []) != rooms:
            due.append((tote, rooms))
    printer = None
    if due:
        printer = _sheet_printer(INV_JOB_PICK_TOTE)
        stamp = int(now.timestamp() * 1000)
        for tote, rooms in due:
            queue_tote_label(pick, tote, actor, f"tote-{tote.id}-{stamp}", printer, rooms)
    state = pick_state(pick, lines)
    short = [{"words": line.words, "short": line.short} for line in lines if line.short]
    message = f"{_plural(len(short), 'line')} short." if short else "Complete."
    offline = bool(due) and not printer_status(printer)["station_seen"]
    if offline:
        # A label waits in the queue until the print station polls, so a person must start it.
        labels = "Tote label" if len(due) == 1 else f"{len(due)} tote labels"
        message += f" {labels} not printed: see a team lead or inventory admin."
    elif due:
        message += f" {_plural(len(due), 'tote label')} printing."
    return {"state": state, "labels": len(due), "short": short, "message": message,
            "warn": bool(short) or offline}
