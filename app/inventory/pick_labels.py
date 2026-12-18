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
from app.inventory.picking import LINE_AT_PICKUP, PickLine, order_lines, pick_for, pickup_rank
from app.inventory.printing import is_sheet, printer_for, request_label
from app.models import (
    Department, EventCycle, InvPick, InvPrinter, InvPrintJob, SupplyOrderDetail, WorkItem,
    WorkPortfolio, WorkType,
)
from app.models.constants import (
    INV_JOB_PICK_ORDER, INV_JOB_SOURCE_BATCH, INV_JOB_SOURCE_SCAN, WORK_ITEM_STATUS_FINALIZED,
)

PICK_NEEDS_SHEET = "Pick labels print on a 4x6 printer. Pick a 4x6 printer."
NOT_PICKABLE = "Only a finalized order that is not closed can be picked."


def _sheet_printer(job_type: str) -> InvPrinter:
    printer = printer_for(job_type)
    if not is_sheet(printer):
        raise InventoryError(PICK_NEEDS_SHEET)
    return printer


def _require_code(code: str) -> None:
    if not can_encode(code):
        raise InventoryError(f"{code} cannot print as a QR code. Ask an inventory admin.")


def kickoff_fields(work_item: WorkItem, lines: list[PickLine]) -> dict:
    """Return what a kickoff label prints. Counts leave out lines picked at pickup."""
    portfolio = db.session.get(WorkPortfolio, work_item.portfolio_id)
    detail = db.session.get(SupplyOrderDetail, work_item.id)
    to_pick = [line for line in lines if line.kind != LINE_AT_PICKUP]
    return {
        "event": portfolio.event_cycle.code,
        "department": portfolio.department.name,
        "public_id": work_item.public_id,
        "pickup": detail.pickup_time if detail else None,
        "line_count": len(to_pick),
        "item_count": sum(line.needed for line in to_pick),
        "at_pickup_count": len(lines) - len(to_pick),
        "printer_count": 0,
    }


def _unprinted_orders(event: EventCycle) -> list[WorkItem]:
    """Finalized, open Supply orders of the event with no kickoff label, in working order."""
    rows = (db.session.query(WorkItem, SupplyOrderDetail, Department)
            .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
            .join(WorkType, WorkType.id == WorkPortfolio.work_type_id)
            .join(Department, Department.id == WorkPortfolio.department_id)
            .outerjoin(SupplyOrderDetail, SupplyOrderDetail.work_item_id == WorkItem.id)
            .outerjoin(InvPick, InvPick.work_item_id == WorkItem.id)
            .filter(WorkType.code == "SUPPLY",
                    WorkPortfolio.event_cycle_id == event.id,
                    WorkItem.status == WORK_ITEM_STATUS_FINALIZED,
                    SupplyOrderDetail.closed_at.is_(None),
                    InvPick.kickoff_printed_at.is_(None))
            .all())
    rows.sort(key=lambda row: (pickup_rank(row[1].pickup_time if row[1] else None),
                               row[2].name, row[0].public_id))
    return [row[0] for row in rows]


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
