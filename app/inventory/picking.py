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
from app.inventory.checks import unit_code
from app.inventory.codes import normalize_code
from app.inventory.labels import PREFIX_ITEM, shape
from app.inventory.ledger import InventoryError
from app.models import (
    Department, EventCycle, InvAllocation, InvContainer, InvPick, InvPickEntry, InvPickTote,
    InvPrintJob, InvStock, InvUnit, SupplyCategory, SupplyItem, SupplyOrderDetail,
    SupplyOrderLineDetail, TechOpsLineDetail,
    TechOpsServiceType, WorkItem, WorkLine, WorkPortfolio, WorkType,
)
from app.models.constants import (
    INV_CONDITION_IN_SERVICE, INV_JOB_ITEM, INV_JOB_SENT, REQUEST_KIND_PRIMARY, WORK_ITEM_STATUS_AWAITING_DISPATCH,
    WORK_ITEM_STATUS_DRAFT, WORK_ITEM_STATUS_FINALIZED, WORK_ITEM_STATUS_NEEDS_INFO,
    WORK_ITEM_STATUS_SUBMITTED, WORK_ITEM_STATUS_UNAPPROVED, WORK_LINE_STATUS_APPROVED,
)

LINE_COUNTED = "COUNTED"
LINE_ASSET = "ASSET"
LINE_AT_PICKUP = "AT_PICKUP"
LINE_PLACEHOLDER = "PLACEHOLDER"
# Lines a picker never fills: shown on the pick, never short.
NOT_PICKED_KINDS = (LINE_AT_PICKUP, LINE_PLACEHOLDER)

PICK_NONE = "NO_PICK"
PICK_LABEL = "LABEL_PRINTED"
PICK_IN_PROGRESS = "IN_PROGRESS"
PICK_PARTIAL = "PARTIAL"
PICK_COMPLETE = "COMPLETE"
# Finished, and every line still short waits only on reserved assets with no number or tag.
PICK_NEEDS_TAGGING = "NEEDS_TAGGING"

PICK_STATE_WORDS = {PICK_NONE: "No pick", PICK_LABEL: "Label printed",
                    PICK_IN_PROGRESS: "In progress", PICK_PARTIAL: "Partial",
                    PICK_NEEDS_TAGGING: "Needs tagging",
                    PICK_COMPLETE: "Complete"}

REOPENED = "This order was reopened. Ask a Supply admin."
RIDES_ON = "These printers ride on {public_id} now. Scan that label."
PRINTER_SERVICE = "PRINTER"


@dataclass(frozen=True)
class PickLine:
    """One line of an order as a picker sees it. `reserved` holds the units leads reserved.

    A TechOps printer line has no Supply item: `item` is None, and `service_type_id`
    names the service any filling asset's item must be linked to, as allocation does.
    """
    work_line_id: int
    item: SupplyItem | None
    words: str
    needed: int
    picked: int
    kind: str
    reserved: tuple[InvUnit, ...]
    service_type_id: int | None = None
    service_name: str | None = None
    room: str | None = None
    category: str | None = None

    @property
    def what(self) -> str:
        """The item or service name, for totals across orders."""
        return self.item.item_name if self.item is not None else self.service_name

    @property
    def leads_reserve(self) -> bool:
        # Only items with Needs pre-allocation can fill a TechOps service, so a
        # printer line always waits for a lead's reservation.
        return self.item is None or self.item.needs_pre_allocation

    @property
    def untagged(self) -> int:
        """Reserved units with no number or tag; no scan can pick them until someone tags them."""
        return sum(1 for unit in self.reserved if unit_code(unit) is None)

    def fills(self, unit: InvUnit) -> bool:
        if self.service_type_id is not None:
            return unit.item.techops_service_type_id == self.service_type_id
        return self.item.id == unit.item_id

    @property
    def short(self) -> int:
        """How many are still to pick. An at-pickup or placeholder line is never short."""
        if self.kind in NOT_PICKED_KINDS:
            return 0
        return max(self.needed - self.picked, 0)


def _kind(item: SupplyItem) -> str:
    if item.is_placeholder:
        return LINE_PLACEHOLDER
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
    """Return the order's live Supply lines with an approved quantity.

    Lines follow the Supply category order, the order the shelves are walked in,
    then line number. A main order adds the department's approved TechOps
    printer lines after them.
    """
    supply = (db.session.query(WorkLine)
              .join(SupplyOrderLineDetail, SupplyOrderLineDetail.work_line_id == WorkLine.id)
              .join(SupplyItem, SupplyItem.id == SupplyOrderLineDetail.item_id)
              .join(SupplyCategory, SupplyCategory.id == SupplyItem.category_id)
              .options(joinedload(WorkLine.supply_detail).joinedload(SupplyOrderLineDetail.item)
                       .joinedload(SupplyItem.category))
              .filter(WorkLine.work_item_id == work_item.id,
                      SupplyOrderLineDetail.removed_at.is_(None),
                      SupplyOrderLineDetail.quantity_approved > 0)
              .order_by(func.coalesce(SupplyCategory.sort_order, 1000000), SupplyCategory.name,
                        WorkLine.line_number).all())
    printers = []
    if work_item.request_kind == REQUEST_KIND_PRIMARY:
        portfolio = db.session.get(WorkPortfolio, work_item.portfolio_id)
        if not _started(printer_only_pick(portfolio.event_cycle_id, portfolio.department_id)):
            printers = _printer_work_lines(portfolio.event_cycle_id, portfolio.department_id)
    picked = _picked_by_line(pick)
    reserved = _reserved_by_line([line.id for line in supply + printers])
    out = [
        PickLine(work_line_id=line.id, item=line.supply_detail.item,
                 words=line.supply_detail.item.item_name,
                 needed=line.supply_detail.quantity_approved,
                 picked=picked.get(line.id, 0), kind=_kind(line.supply_detail.item),
                 reserved=tuple(reserved.get(line.id, ())),
                 category=line.supply_detail.item.category.name)
        for line in supply
    ]
    return out + _printer_pick_lines(printers, picked, reserved)


def _printer_work_lines(event_cycle_id: int, department_id: int) -> list[WorkLine]:
    """The department's approved TechOps printer lines for the event, oldest first."""
    return (db.session.query(WorkLine)
            .join(WorkItem, WorkItem.id == WorkLine.work_item_id)
            .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
            .join(TechOpsLineDetail, TechOpsLineDetail.work_line_id == WorkLine.id)
            .join(TechOpsServiceType, TechOpsServiceType.id == TechOpsLineDetail.service_type_id)
            .options(joinedload(WorkLine.techops_detail))
            .filter(WorkPortfolio.event_cycle_id == event_cycle_id,
                    WorkPortfolio.department_id == department_id,
                    WorkPortfolio.is_archived.is_(False),
                    WorkItem.is_archived.is_(False),
                    WorkItem.status != WORK_ITEM_STATUS_DRAFT,
                    WorkLine.status == WORK_LINE_STATUS_APPROVED,
                    TechOpsServiceType.code == PRINTER_SERVICE)
            .order_by(WorkItem.id, WorkLine.line_number).all())


def _printer_pick_lines(lines: list[WorkLine], picked: dict[int, int],
                        reserved: dict[int, list[InvUnit]]) -> list[PickLine]:
    out = []
    for line in lines:
        detail = line.techops_detail
        room = line_room(line)
        name = detail.service_type.name
        out.append(PickLine(
            work_line_id=line.id, item=None, words=f"{name} · {room}" if room else name,
            needed=detail.quantity or 1, picked=picked.get(line.id, 0), kind=LINE_ASSET,
            reserved=tuple(reserved.get(line.id, ())), service_type_id=detail.service_type_id,
            service_name=name, room=room))
    return out


def printer_lines(event_cycle_id: int, department_id: int,
                  pick: InvPick | None = None) -> list[PickLine]:
    """Return a department's approved TechOps printer lines as pick lines, read live."""
    lines = _printer_work_lines(event_cycle_id, department_id)
    return _printer_pick_lines(lines, _picked_by_line(pick),
                               _reserved_by_line([line.id for line in lines]))


def line_room(line: WorkLine) -> str | None:
    """Name the room a TechOps line is installed in: the event's name for it, else its own.

    A line with no room falls back to the department's own location text.
    """
    detail = line.techops_detail
    if detail is None:
        return None
    if detail.space_id is not None:
        # Imported here: app/inventory/* must not import app.routes.* at module level.
        from app.routes.spaces.queries import spaces_for_department
        portfolio = line.work_item.portfolio
        names = {e["space"].id: e["display_name"]
                 for e in spaces_for_department(portfolio.department_id,
                                                portfolio.event_cycle_id)}
        return names.get(detail.space_id) or detail.space.name
    return (detail.location or "").strip() or None


def pick_lines(pick: InvPick) -> list[PickLine]:
    """Return a pick's lines: its order's lines, or the department's printers for a printer-only pick."""
    if pick.work_item_id is not None:
        return order_lines(pick.work_item, pick)
    return printer_lines(pick.event_cycle_id, pick.department_id, pick)


def printer_only_code(event: EventCycle, department: Department) -> str:
    """Return what a printer-only kickoff label's QR holds, for example `SMF27-GUESTSVC-PRINTERS`."""
    return normalize_code(f"{event.code}-{department.code}-PRINTERS")


def printer_pick_codes(event: EventCycle, lines) -> dict[int, str]:
    """Map each TechOps printer line among `lines` to the code of the pick it rides on.

    The CT60 names that code when it asks for a reservation, so Allocation shows it
    beside the line. Each department's code is looked up once.
    """
    printer_ids = {type_id for (type_id,) in db.session.query(TechOpsServiceType.id)
                   .filter(TechOpsServiceType.code == PRINTER_SERVICE)}
    by_department: dict[int, str] = {}
    codes = {}
    for line in lines:
        if line.work_line_id is None or line.service_type_id not in printer_ids:
            continue
        if line.department_id not in by_department:
            main = printers_main_order(event.id, line.department_id)
            by_department[line.department_id] = (
                main.public_id if main is not None
                else printer_only_code(event, db.session.get(Department, line.department_id)))
        codes[line.work_line_id] = by_department[line.department_id]
    return codes


def printer_only_pick(event_cycle_id: int, department_id: int) -> InvPick | None:
    return (db.session.query(InvPick)
            .filter_by(event_cycle_id=event_cycle_id, department_id=department_id,
                       work_item_id=None).first())


def _started(pick: InvPick | None) -> bool:
    # A tote alone counts as started: the printers must stay where that tote is.
    return pick is not None and (_has_rows(InvPickTote, pick) or _has_rows(InvPickEntry, pick))


def main_order(event_cycle_id: int, department_id: int) -> WorkItem | None:
    """Return the department's finalized, not-closed main Supply order for the event."""
    return (db.session.query(WorkItem)
            .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
            .join(WorkType, WorkType.id == WorkPortfolio.work_type_id)
            .outerjoin(SupplyOrderDetail, SupplyOrderDetail.work_item_id == WorkItem.id)
            .filter(WorkType.code == "SUPPLY",
                    WorkPortfolio.event_cycle_id == event_cycle_id,
                    WorkPortfolio.department_id == department_id,
                    WorkItem.request_kind == REQUEST_KIND_PRIMARY,
                    WorkItem.status == WORK_ITEM_STATUS_FINALIZED,
                    SupplyOrderDetail.closed_at.is_(None))
            .order_by(WorkItem.id).first())


# A main order in one of these states will finalize, and its printers will ride on it.
IN_REVIEW = (WORK_ITEM_STATUS_AWAITING_DISPATCH, WORK_ITEM_STATUS_SUBMITTED,
             WORK_ITEM_STATUS_NEEDS_INFO, WORK_ITEM_STATUS_UNAPPROVED)


def main_order_in_review(event_cycle_id: int, department_id: int) -> WorkItem | None:
    """Return the department's main Supply order for the event while it is still in review.

    A reopened order is back in review, so it counts too. A draft does not: it may
    never be submitted.
    """
    return (db.session.query(WorkItem)
            .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
            .join(WorkType, WorkType.id == WorkPortfolio.work_type_id)
            .filter(WorkType.code == "SUPPLY",
                    WorkPortfolio.event_cycle_id == event_cycle_id,
                    WorkPortfolio.department_id == department_id,
                    WorkPortfolio.is_archived.is_(False),
                    WorkItem.is_archived.is_(False),
                    WorkItem.request_kind == REQUEST_KIND_PRIMARY,
                    WorkItem.status.in_(IN_REVIEW))
            .order_by(WorkItem.id).first())


def printers_main_order(event_cycle_id: int, department_id: int) -> WorkItem | None:
    """Return the main order the department's printers ride on, or None when they ride alone.

    Printers ride alone with no open main order, and also once a printer-only pick
    has a tote or an entry: they stay on it after a main order finalizes.
    """
    if _started(printer_only_pick(event_cycle_id, department_id)):
        return None
    return main_order(event_cycle_id, department_id)


def printer_only_pick_for(event: EventCycle, department: Department) -> InvPick:
    """Return the department's printer-only pick, creating it when it has none yet."""
    pick = printer_only_pick(event.id, department.id)
    if pick is not None:
        return pick
    pick = InvPick(event_cycle_id=event.id, department_id=department.id, work_item_id=None,
                   code=printer_only_code(event, department))
    db.session.add(pick)
    db.session.flush()
    return pick


@dataclass(frozen=True)
class PrinterOnlyRow:
    """A department whose approved printers have no main order to ride on."""
    department: Department
    code: str
    printers: int
    pick: InvPick | None
    state: str


def printer_only_rows(event: EventCycle) -> list[PrinterOnlyRow]:
    """Return the event's departments whose printers ride alone, by department name."""
    dept_ids = {dept_id for (dept_id,) in (
        db.session.query(WorkPortfolio.department_id)
        .join(WorkItem, WorkItem.portfolio_id == WorkPortfolio.id)
        .join(WorkLine, WorkLine.work_item_id == WorkItem.id)
        .join(TechOpsLineDetail, TechOpsLineDetail.work_line_id == WorkLine.id)
        .join(TechOpsServiceType, TechOpsServiceType.id == TechOpsLineDetail.service_type_id)
        .filter(WorkPortfolio.event_cycle_id == event.id,
                WorkLine.status == WORK_LINE_STATUS_APPROVED,
                TechOpsServiceType.code == PRINTER_SERVICE).distinct())}
    rows = []
    for department in db.session.query(Department).filter(Department.id.in_(dept_ids)):
        if printers_main_order(event.id, department.id) is not None:
            continue
        pick = printer_only_pick(event.id, department.id)
        # Hold the printers back while a main order is in review; they ride on it once
        # it finalizes. A printer-only pick already started keeps them.
        if not _started(pick) and main_order_in_review(event.id, department.id) is not None:
            continue
        lines = printer_lines(event.id, department.id, pick)
        if not lines:
            continue
        rows.append(PrinterOnlyRow(
            department=department, code=printer_only_code(event, department),
            printers=sum(line.needed for line in lines), pick=pick,
            state=pick_state(pick, lines)))
    return sorted(rows, key=lambda row: row.department.name.casefold())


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
    short = [line for line in lines if line.short]
    if not short:
        return PICK_COMPLETE
    return PICK_NEEDS_TAGGING if all(line.short <= line.untagged for line in short) \
        else PICK_PARTIAL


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


@dataclass(frozen=True)
class OpenOrder:
    """A finalized, open Supply order of one event, with what the picking pages show of it."""
    work_item: WorkItem
    detail: SupplyOrderDetail | None
    department: Department
    pick: InvPick | None


def open_orders(event: EventCycle) -> list[OpenOrder]:
    """Return the event's finalized, not-closed Supply orders by pickup time, then department."""
    rows = (db.session.query(WorkItem, SupplyOrderDetail, Department, InvPick)
            .join(WorkPortfolio, WorkPortfolio.id == WorkItem.portfolio_id)
            .join(WorkType, WorkType.id == WorkPortfolio.work_type_id)
            .join(Department, Department.id == WorkPortfolio.department_id)
            .outerjoin(SupplyOrderDetail, SupplyOrderDetail.work_item_id == WorkItem.id)
            .outerjoin(InvPick, InvPick.work_item_id == WorkItem.id)
            .filter(WorkType.code == "SUPPLY",
                    WorkPortfolio.event_cycle_id == event.id,
                    WorkItem.status == WORK_ITEM_STATUS_FINALIZED,
                    SupplyOrderDetail.closed_at.is_(None))
            .all())
    rows.sort(key=lambda row: (pickup_rank(row[1].pickup_time if row[1] else None),
                               row[2].name.casefold(), row[0].public_id))
    return [OpenOrder(*row) for row in rows]


@dataclass(frozen=True)
class OrderRow:
    """One order on the Picking page."""
    work_item: WorkItem
    department: Department
    pickup: str | None
    state: str
    short_lines: int
    totes: tuple[str, ...]
    lines: tuple[PickLine, ...]
    pick: InvPick | None = None
    over_picked: bool = False


def _tote_codes(pick_ids: list[int]) -> dict[int, list[str]]:
    codes: dict[int, list[str]] = {}
    if not pick_ids:
        return codes
    rows = (db.session.query(InvPickTote.pick_id, InvContainer.label_code)
            .join(InvContainer, InvContainer.id == InvPickTote.container_id)
            .filter(InvPickTote.pick_id.in_(pick_ids))
            .order_by(InvPickTote.id).all())
    for pick_id, code in rows:
        codes.setdefault(pick_id, []).append(code)
    return codes


def _picked_lines(pick_ids: list[int]) -> dict[int, dict[int | None, int]]:
    """Picked amount by work line, per pick, in one grouped query."""
    out: dict[int, dict[int | None, int]] = {}
    if not pick_ids:
        return out
    rows = (db.session.query(InvPickEntry.pick_id, InvPickEntry.work_line_id,
                             func.sum(InvPickEntry.quantity))
            .filter(InvPickEntry.pick_id.in_(pick_ids))
            .group_by(InvPickEntry.pick_id, InvPickEntry.work_line_id).all())
    for pick_id, line_id, quantity in rows:
        out.setdefault(pick_id, {})[line_id] = int(quantity or 0)
    return out


def _over_picked(picked: dict[int | None, int], lines: list[PickLine]) -> bool:
    """True when a line has more picked than it now asks for, or picked lines left the order.

    Entries stay when an order is reopened and cut, so this is how the Picking
    page shows what to take back out of the totes.
    """
    needed = {line.work_line_id: line.needed for line in lines}
    return any(quantity > needed.get(line_id, 0) for line_id, quantity in picked.items())


def pick_overview(event: EventCycle) -> list[OrderRow]:
    """Return one row per open order of the event, in pickup order."""
    orders = open_orders(event)
    pick_ids = [o.pick.id for o in orders if o.pick is not None]
    totes = _tote_codes(pick_ids)
    picked = _picked_lines(pick_ids)
    out = []
    for order in orders:
        lines = order_lines(order.work_item, order.pick)
        out.append(OrderRow(
            work_item=order.work_item, department=order.department,
            pickup=order.detail.pickup_time if order.detail else None,
            state=pick_state(order.pick, lines),
            short_lines=sum(1 for line in lines if line.short),
            totes=tuple(totes.get(order.pick.id, ())) if order.pick else (),
            lines=tuple(lines), pick=order.pick,
            over_picked=_over_picked(picked.get(order.pick.id, {}), lines)
            if order.pick else False))
    return out


@dataclass(frozen=True)
class PoolRow:
    """One at-pickup item: what open orders wait to collect against what is on hand."""
    item: SupplyItem
    waiting: int
    on_hand: int
    approximate: bool

    @property
    def name(self) -> str:
        return self.item.item_name

    @property
    def short(self) -> bool:
        return self.waiting > self.on_hand


def pool_check(rows: list[OrderRow]) -> list[PoolRow]:
    """Total each at-pickup item over every open order, by name, against what is on hand.

    On hand is counted stock for a counted item, and in-service assets for an
    asset item. Assets already in a tote or held for an order still count; the
    pool is a rough check for the supply run, not a reservation.
    """
    waiting: dict[int, list] = {}
    for row in rows:
        for line in row.lines:
            if line.kind == LINE_AT_PICKUP:
                entry = waiting.setdefault(line.item.id, [line.item, 0])
                entry[1] += line.needed
    if not waiting:
        return []
    ids = list(waiting)
    stock = dict(db.session.query(InvStock.item_id, func.sum(InvStock.quantity))
                 .filter(InvStock.item_id.in_(ids), InvStock.quantity > 0)
                 .group_by(InvStock.item_id).all())
    rough = {item_id for (item_id,) in db.session.query(InvStock.item_id)
             .filter(InvStock.item_id.in_(ids), InvStock.quantity > 0,
                     InvStock.is_approximate.is_(True)).distinct()}
    units = dict(db.session.query(InvUnit.item_id, func.count(InvUnit.id))
                 .filter(InvUnit.item_id.in_(ids),
                         InvUnit.condition == INV_CONDITION_IN_SERVICE)
                 .group_by(InvUnit.item_id).all())
    out = []
    for item_id, (item, needed) in waiting.items():
        on_hand = units.get(item_id, 0) if item.is_serialized else int(stock.get(item_id) or 0)
        out.append(PoolRow(item=item, waiting=needed, on_hand=on_hand,
                           approximate=not item.is_serialized and item_id in rough))
    return sorted(out, key=lambda row: row.name.casefold())


@dataclass(frozen=True)
class NoBarcodeRow:
    """A counted item that cannot be picked yet; `numbered` means it has an I- number."""
    item: SupplyItem
    orders: tuple[str, ...]
    numbered: bool


def no_barcode_items(rows: list[OrderRow]) -> list[NoBarcodeRow]:
    """List counted items on open orders that have no barcode label yet, with their orders.

    Counted items are picked by barcode only, so each needs its I- label first. An I-
    number counts as labeled only once an item label for it was sent to a printer; a
    downloaded .zpl file leaves no record. A maker barcode is printed on the box.
    """
    found: dict[int, tuple[SupplyItem, list[str]]] = {}
    for row in rows:
        for line in row.lines:
            # A TechOps printer line riding on the order has no Supply item.
            if line.kind != LINE_COUNTED:
                continue
            barcode = line.item.barcode
            if not barcode or _is_item_number(barcode):
                ids = found.setdefault(line.item.id, (line.item, []))[1]
                if row.work_item.public_id not in ids:
                    ids.append(row.work_item.public_id)
    numbers = {item.barcode for item, _ in found.values() if item.barcode}
    sent = {code for (code,) in db.session.query(InvPrintJob.code).filter(
        InvPrintJob.job_type == INV_JOB_ITEM, InvPrintJob.status == INV_JOB_SENT,
        InvPrintJob.code.in_(numbers))} if numbers else set()
    return [NoBarcodeRow(item, tuple(ids), bool(item.barcode))
            for item, ids in sorted(found.values(), key=lambda pair: pair[0].item_name.casefold())
            if item.barcode not in sent]


def _is_item_number(code: str) -> bool:
    code = code.upper()
    return code.startswith(PREFIX_ITEM) and shape(code) == code


# Orders whose shortfall is known: someone has started picking them.
SHOPPING_STATES = (PICK_IN_PROGRESS, PICK_PARTIAL, PICK_NEEDS_TAGGING)


@dataclass(frozen=True)
class ShoppingRow:
    """One item or service on a Shopping list, with the orders that need it."""
    what: str
    quantity: int
    orders: tuple[str, ...]
    approximate: bool = False


@dataclass(frozen=True)
class ShoppingLists:
    """What started orders lack, split by what fixes it: buying, picking, or a reservation."""
    buy: list[ShoppingRow]
    not_picked: list[ShoppingRow]
    needs_reservation: list[ShoppingRow]


class _Tally:
    """Quantities and order codes per name, in the order orders were first seen."""

    def __init__(self):
        self.amounts: dict[str, int] = {}
        self.orders: dict[str, list[str]] = {}

    def add(self, what: str, quantity: int, order: str) -> None:
        if quantity <= 0:
            return
        self.amounts[what] = self.amounts.get(what, 0) + quantity
        codes = self.orders.setdefault(what, [])
        if order not in codes:
            codes.append(order)

    def rows(self, approximate: set[str] = frozenset()) -> list[ShoppingRow]:
        out = [ShoppingRow(what, quantity, tuple(self.orders[what]), what in approximate)
               for what, quantity in self.amounts.items()]
        return sorted(out, key=lambda row: (-row.quantity, row.what.casefold()))


def _event_pick_ids(rows: list[OrderRow]) -> list[int]:
    events = {row.pick.event_cycle_id for row in rows if row.pick is not None}
    if not events:
        return []
    return [pick_id for (pick_id,) in db.session.query(InvPick.id)
            .filter(InvPick.event_cycle_id.in_(events))]


def _available(items: dict[int, SupplyItem], pick_ids: list[int]) -> dict[int, int]:
    """What the warehouse can still give each item, after what the event's picks already hold.

    Picking never moves counted stock, so counted entries are taken off the shelf
    total here. An asset is available when it is in service, in no tote, and not
    reserved for any line.
    """
    ids = list(items)
    stock = dict(db.session.query(InvStock.item_id, func.sum(InvStock.quantity))
                 .filter(InvStock.item_id.in_(ids), InvStock.quantity > 0)
                 .group_by(InvStock.item_id).all())
    taken = dict(db.session.query(InvPickEntry.item_id, func.sum(InvPickEntry.quantity))
                 .filter(InvPickEntry.pick_id.in_(pick_ids), InvPickEntry.unit_id.is_(None),
                         InvPickEntry.item_id.in_(ids))
                 .group_by(InvPickEntry.item_id).all()) if pick_ids else {}
    in_totes = (db.session.query(InvPickEntry.unit_id)
                .filter(InvPickEntry.pick_id.in_(pick_ids), InvPickEntry.unit_id.isnot(None))
                if pick_ids else None)
    units_query = (db.session.query(InvUnit.item_id, func.count(InvUnit.id))
                   .filter(InvUnit.item_id.in_(ids),
                           InvUnit.condition == INV_CONDITION_IN_SERVICE,
                           ~InvUnit.id.in_(db.session.query(InvAllocation.unit_id))))
    if in_totes is not None:
        units_query = units_query.filter(~InvUnit.id.in_(in_totes))
    units = dict(units_query.group_by(InvUnit.item_id).all())
    out = {}
    for item_id, item in items.items():
        if item.is_serialized:
            out[item_id] = int(units.get(item_id, 0))
        else:
            out[item_id] = max(int(stock.get(item_id) or 0) - int(taken.get(item_id) or 0), 0)
    return out


def _picked_unit_ids(pick_ids: list[int]) -> set[int]:
    if not pick_ids:
        return set()
    return {unit_id for (unit_id,) in db.session.query(InvPickEntry.unit_id)
            .filter(InvPickEntry.pick_id.in_(pick_ids), InvPickEntry.unit_id.isnot(None))}


def shopping_lists(rows: list[OrderRow]) -> ShoppingLists:
    """Split what started orders still lack into Buy, Not picked yet, and Needs a reservation.

    Only In progress, Partial and Needs tagging orders count; an order no one has
    started is not yet known to be short. A line leads reserve counts its reserved,
    tagged, untaken assets as not picked and the rest as needing a reservation;
    untagged reserved assets are on no list, since Needs tagging covers them.
    """
    started = [row for row in rows if row.state in SHOPPING_STATES]
    pick_ids = _event_pick_ids(started)
    picked_units = _picked_unit_ids(pick_ids)
    buy, not_picked, reserve = _Tally(), _Tally(), _Tally()
    need: dict[int, list[tuple[str, int]]] = {}
    items: dict[int, SupplyItem] = {}
    for row in started:
        order = row.work_item.public_id
        for line in row.lines:
            if not line.short:
                continue
            if line.leads_reserve:
                untaken = [unit for unit in line.reserved if unit.id not in picked_units]
                tagged = sum(1 for unit in untaken if unit_code(unit) is not None)
                not_picked.add(line.what, min(tagged, line.short), order)
                reserve.add(line.what, max(line.short - len(untaken), 0), order)
                continue
            items[line.item.id] = line.item
            need.setdefault(line.item.id, []).append((order, line.short))
    if need:
        available = _available(items, pick_ids)
        rough = {item_id for (item_id,) in db.session.query(InvStock.item_id)
                 .filter(InvStock.item_id.in_(list(need)), InvStock.quantity > 0,
                         InvStock.is_approximate.is_(True)).distinct()}
        for item_id, wants in need.items():
            left = available[item_id]
            for order, short in wants:
                from_shelf = min(short, left)
                left -= from_shelf
                not_picked.add(items[item_id].item_name, from_shelf, order)
                buy.add(items[item_id].item_name, short - from_shelf, order)
    approximate = {items[item_id].item_name for item_id in need if item_id in rough} \
        if need else set()
    return ShoppingLists(buy=buy.rows(approximate), not_picked=not_picked.rows(approximate),
                         needs_reservation=reserve.rows())
