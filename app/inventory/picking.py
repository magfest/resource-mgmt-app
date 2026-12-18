"""Picking: what a department order needs, what is in its totes, and its state.

Lines are read live from the Supply order and never written to it. Complete and
Partial are computed here at display time, so an order raised after Finish
reads Partial with no write. Nothing in this module commits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app import db
from app.inventory.codes import normalize_code
from app.inventory.ledger import InventoryError
from app.models import (
    InvAllocation, InvPick, InvPickEntry, InvPickTote, InvUnit, SupplyItem,
    SupplyOrderDetail, SupplyOrderLineDetail, WorkItem, WorkLine, WorkPortfolio, WorkType,
)
from app.models.constants import WORK_ITEM_STATUS_FINALIZED

LINE_COUNTED = "COUNTED"
LINE_ASSET = "ASSET"
LINE_AT_PICKUP = "AT_PICKUP"

PICK_NONE = "NO_PICK"
PICK_LABEL = "LABEL_PRINTED"
PICK_IN_PROGRESS = "IN_PROGRESS"
PICK_PARTIAL = "PARTIAL"
PICK_COMPLETE = "COMPLETE"

REOPENED = "This order was reopened. Ask a Supply admin."


@dataclass(frozen=True)
class PickLine:
    """One line of an order as a picker sees it. `reserved` holds the units leads reserved."""
    work_line_id: int
    item: SupplyItem
    words: str
    needed: int
    picked: int
    kind: str
    reserved: tuple[InvUnit, ...]

    @property
    def short(self) -> int:
        """How many are still to pick. An at-pickup line is never short."""
        if self.kind == LINE_AT_PICKUP:
            return 0
        return max(self.needed - self.picked, 0)


def _kind(item: SupplyItem) -> str:
    if item.pick_at_pickup:
        return LINE_AT_PICKUP
    return LINE_ASSET if item.is_serialized else LINE_COUNTED


def _picked_by_line(pick: InvPick | None) -> dict[int, int]:
    if pick is None:
        return {}
    rows = (db.session.query(InvPickEntry.work_line_id, func.sum(InvPickEntry.quantity))
            .filter(InvPickEntry.pick_id == pick.id, InvPickEntry.work_line_id.isnot(None))
            .group_by(InvPickEntry.work_line_id).all())
    return {line_id: int(total) for line_id, total in rows}


def _reserved_by_line(line_ids: list[int]) -> dict[int, list[InvUnit]]:
    reserved: dict[int, list[InvUnit]] = {}
    if not line_ids:
        return reserved
    rows = (db.session.query(InvAllocation).options(joinedload(InvAllocation.unit))
            .filter(InvAllocation.work_line_id.in_(line_ids))
            .order_by(InvAllocation.unit_id).all())
    for row in rows:
        reserved.setdefault(row.work_line_id, []).append(row.unit)
    return reserved


def order_lines(work_item: WorkItem, pick: InvPick | None) -> list[PickLine]:
    """Return the order's live Supply lines with an approved quantity, in line order."""
    lines = (db.session.query(WorkLine)
             .join(SupplyOrderLineDetail, SupplyOrderLineDetail.work_line_id == WorkLine.id)
             .options(joinedload(WorkLine.supply_detail).joinedload(SupplyOrderLineDetail.item))
             .filter(WorkLine.work_item_id == work_item.id,
                     SupplyOrderLineDetail.removed_at.is_(None),
                     SupplyOrderLineDetail.quantity_approved > 0)
             .order_by(WorkLine.line_number).all())
    picked = _picked_by_line(pick)
    reserved = _reserved_by_line([line.id for line in lines])
    return [
        PickLine(work_line_id=line.id, item=line.supply_detail.item,
                 words=line.supply_detail.item.item_name,
                 needed=line.supply_detail.quantity_approved,
                 picked=picked.get(line.id, 0), kind=_kind(line.supply_detail.item),
                 reserved=tuple(reserved.get(line.id, ())))
        for line in lines
    ]


def _has_rows(model, pick: InvPick) -> bool:
    # Queried, not read from pick.totes: a relationship loaded earlier in the
    # request would miss a tote added since.
    return db.session.query(model.id).filter(model.pick_id == pick.id).first() is not None


def pick_state(pick: InvPick | None, lines: list[PickLine]) -> str:
    """Return the order's pick state. Opening an order writes nothing, so it moves no state."""
    if pick is None:
        return PICK_NONE
    # A Finish with nothing picked, when nothing was in stock, reads Partial, not Label printed.
    if pick.finished_at is None and not _has_rows(InvPickTote, pick) \
            and not _has_rows(InvPickEntry, pick):
        return PICK_LABEL
    if pick.finished_at is None or (
            pick.last_write_at is not None and pick.last_write_at > pick.finished_at):
        return PICK_IN_PROGRESS
    return PICK_PARTIAL if any(line.short for line in lines) else PICK_COMPLETE


def pickable_order(code: str | None) -> WorkItem | None:
    """Return the Supply order with this public ID, or None when no order has it.

    Raises:
        InventoryError: The order is not finalized, or it is closed.
    """
    public_id = normalize_code(code)
    if not public_id:
        return None
    work_item = (db.session.query(WorkItem)
                 .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
                 .join(WorkType, WorkType.id == WorkPortfolio.work_type_id)
                 .filter(WorkType.code == "SUPPLY", WorkItem.public_id == public_id)
                 .first())
    if work_item is None:
        return None
    detail = db.session.get(SupplyOrderDetail, work_item.id)
    if work_item.status != WORK_ITEM_STATUS_FINALIZED or (
            detail is not None and detail.closed_at is not None):
        raise InventoryError(REOPENED)
    return work_item


def pick_for(work_item: WorkItem) -> InvPick:
    """Return the order's pick, creating it when the order has none yet."""
    pick = db.session.query(InvPick).filter_by(work_item_id=work_item.id).first()
    if pick is not None:
        return pick
    portfolio = db.session.get(WorkPortfolio, work_item.portfolio_id)
    pick = InvPick(event_cycle_id=portfolio.event_cycle_id,
                   department_id=portfolio.department_id,
                   work_item_id=work_item.id, code=work_item.public_id)
    db.session.add(pick)
    db.session.flush()
    return pick


def mark_written(pick: InvPick) -> None:
    """Record a write. After Finish, this turns the order back to in progress."""
    pick.last_write_at = datetime.utcnow()


def pickup_rank(pickup_time: str | None) -> int:
    """Sort key for a pickup time: the order of the requester's choices, unknown and Other last."""
    # Imported here: a module-level import loads the Supply routes package into
    # every inventory import.
    from app.routes.work.supply.form_utils import PICKUP_TIME_OPTIONS, PICKUP_TIME_OTHER
    if pickup_time in PICKUP_TIME_OPTIONS and pickup_time != PICKUP_TIME_OTHER:
        return PICKUP_TIME_OPTIONS.index(pickup_time)
    return len(PICKUP_TIME_OPTIONS)
