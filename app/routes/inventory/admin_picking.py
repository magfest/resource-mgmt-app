"""The Picking page: one event's orders by pick state, kickoff printing, and the shopping list."""
import secrets
from collections import Counter

from flask import abort, flash, redirect, request, url_for

from app import db
from app.inventory.demand import allocation_events, pick_event
from app.inventory.item_rights import is_supply_admin
from app.inventory.ledger import InventoryError
from app.inventory.pick_labels import (
    kickoff_count, print_kickoff_labels, print_printer_only, reprint_kickoff,
)
from app.inventory.picking import (
    PICK_COMPLETE, PICK_IN_PROGRESS, PICK_LABEL, PICK_NONE, PICK_PARTIAL, pick_overview,
    pickable_order, printer_only_rows, shopping_list,
)
from app.models import Department, EventCycle, WorkItem
from app.routes import get_user_ctx

from . import inventory_bp
from .allocation_pages import _int
from .helpers import admin_actor, render_inventory_page, require_picking_reader, require_supply_admin

STATE_WORDS = {PICK_NONE: "No pick", PICK_LABEL: "Label printed",
               PICK_IN_PROGRESS: "In progress", PICK_PARTIAL: "Partial",
               PICK_COMPLETE: "Complete"}
COUNT_CHANGED = "The number changed. Check it and press again."
_TOKEN_MAX = 32


def _page_token() -> str:
    """Return the page's token, or a fresh one when it is missing or malformed."""
    token = (request.form.get("page_token") or "").strip()
    if token and len(token) <= _TOKEN_MAX and token.isalnum() and token.isascii():
        return token
    return secrets.token_hex(8)


def _supply_order(work_item: WorkItem) -> WorkItem | None:
    """Return the work item when it is a Supply order in any status, else None."""
    try:
        return pickable_order(work_item.public_id)
    except InventoryError:
        return work_item


def _back(event_id: int | None):
    return redirect(url_for("inventory.picking", event=event_id))


@inventory_bp.get("/picking")
@require_picking_reader
def picking():
    events = allocation_events()
    event = pick_event(events, _int(request.args.get("event")))
    rows = pick_overview(event) if event else []
    counts = Counter(row.state for row in rows)
    return render_inventory_page(
        "inventory/picking.html", events=events, event=event, rows=rows,
        counts=[(STATE_WORDS[state], counts.get(state, 0)) for state in STATE_WORDS],
        state_words=STATE_WORDS, shopping=shopping_list(rows),
        printer_rows=printer_only_rows(event) if event else [],
        unprinted=kickoff_count(event) if event else 0,
        can_print=is_supply_admin(get_user_ctx()), page_token=secrets.token_hex(8))


@inventory_bp.post("/picking/print")
@require_supply_admin
def picking_print():
    """Queue kickoff labels for every unprinted order, if the count is the one the page showed."""
    event = db.session.get(EventCycle, request.form.get("event_id", type=int) or 0)
    if event is None:
        abort(404)
    if request.form.get("count", type=int) != kickoff_count(event):
        flash(COUNT_CHANGED, "error")
        return _back(event.id)
    try:
        queued = print_kickoff_labels(event, admin_actor())
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return _back(event.id)
    db.session.commit()
    flash(f"{queued} kickoff label{'' if queued == 1 else 's'} queued.", "success")
    return _back(event.id)


@inventory_bp.post("/picking/<int:work_item_id>/reprint")
@require_supply_admin
def picking_reprint(work_item_id: int):
    """Queue one kickoff label. One page load queues at most one per order."""
    work_item = db.session.get(WorkItem, work_item_id)
    # Only a Supply order has a kickoff label; any other work item is not found here.
    if work_item is None or _supply_order(work_item) is None:
        abort(404)
    event_id = work_item.portfolio.event_cycle_id
    try:
        reprint_kickoff(work_item, admin_actor(),
                        f"kickoff-{work_item.id}-{_page_token()}")
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return _back(event_id)
    db.session.commit()
    flash(f"Kickoff label for {work_item.public_id} queued.", "success")
    return _back(event_id)


@inventory_bp.post("/picking/printers/<int:department_id>/print")
@require_picking_reader
def picking_printers_print(department_id: int):
    """Queue a printer-only kickoff label. One page load queues at most one per department."""
    event = db.session.get(EventCycle, request.form.get("event_id", type=int) or 0)
    department = db.session.get(Department, department_id)
    if event is None or department is None:
        abort(404)
    try:
        job = print_printer_only(event, department, admin_actor(),
                                 f"printers-{event.id}-{department.id}-{_page_token()}")
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return _back(event.id)
    db.session.commit()
    flash(f"Printer label {job.code} queued.", "success")
    return _back(event.id)
