"""The Picking page: one event's orders by pick state, kickoff printing, and the shopping list."""
import secrets
from collections import Counter

from flask import abort, flash, redirect, request, url_for

from app import db
from app.inventory.demand import allocation_events, pick_event
from app.inventory.item_numbers import give_item_number
from app.inventory.item_rights import is_supply_admin
from app.inventory.people import names_for
from app.inventory.pick_fixes import (
    entry_words, move_entry, pick_history, reduce_entry, remove_entry, remove_tote,
    reprint_tote,
)
from app.inventory.ledger import InventoryError
from app.inventory.lensrentals import summary_lines
from app.inventory.pick_labels import (
    kickoff_count, print_kickoff_labels, print_printer_only, reprint_kickoff,
)
from app.inventory.picking import (
    PICK_STATE_WORDS, pick_overview,
    no_barcode_items, pick_lines, pick_state, pickable_order, pool_check, printer_only_rows,
    shopping_lists,
)
from app.inventory.printing import missing_routes, print_item
from app.models import (
    Department, EventCycle, InvPick, InvPickEntry, InvPickTote, InvPrintJob, WorkItem,
)
from app.models.constants import (
    INV_JOB_CLAIMED, INV_JOB_ITEM, INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE, INV_JOB_QUEUED,
)
from app.routes import get_user_ctx

from . import inventory_bp
from .allocation_pages import _int
from .helpers import (
    admin_actor, is_inventory_operator, render_inventory_page, require_inventory_admin,
    require_inventory_operator, require_picking_reader, require_supply_admin,
)

STATE_WORDS = PICK_STATE_WORDS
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
        lensrentals=summary_lines(event.id) if event else {},
        counts=[(STATE_WORDS[state], counts.get(state, 0)) for state in STATE_WORDS],
        state_words=STATE_WORDS, shopping=shopping_lists(rows),
        printer_rows=printer_only_rows(event) if event else [],
        pool=pool_check(rows), no_barcode=no_barcode_items(rows),
        unprinted=kickoff_count(event) if event else 0,
        missing_printers=missing_routes((INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE, INV_JOB_ITEM)),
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


@inventory_bp.post("/picking/item-labels")
@require_inventory_admin
def picking_item_labels():
    """Number and queue a label for every item on the no-barcode list the page showed.

    An item whose label is already waiting at the printer is skipped, so a second
    press does not print it twice.
    """
    event = db.session.get(EventCycle, request.form.get("event", type=int) or 0)
    if event is None:
        abort(404)
    back = redirect(url_for("inventory.picking", event=event.id, _anchor="no-barcode"))
    rows = no_barcode_items(pick_overview(event))
    if request.form.get("expected", type=int) != len(rows):
        flash(COUNT_CHANGED, "error")
        return back
    token, actor, queued = _page_token(), admin_actor(), 0
    try:
        for row in rows:
            give_item_number(row.item, get_user_ctx())
            waiting = db.session.query(InvPrintJob.id).filter(
                InvPrintJob.job_type == INV_JOB_ITEM, InvPrintJob.code == row.item.label_code,
                InvPrintJob.status.in_((INV_JOB_QUEUED, INV_JOB_CLAIMED))).first()
            if waiting is None:
                print_item(row.item, actor, client_request_id=f"{token}-{row.item.id}")
                queued += 1
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return back
    db.session.commit()
    flash(f"{queued} item label{'' if queued == 1 else 's'} queued. "
          "Each item leaves this list once its label prints.", "success")
    return back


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
    if request.form.get("from_order"):
        portfolio = work_item.portfolio
        return redirect(url_for("work.supply_order_detail",
                                event=portfolio.event_cycle.code,
                                dept=portfolio.department.code, public_id=work_item.public_id))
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


def _pick_or_404(pick_id: int) -> InvPick:
    pick = db.session.get(InvPick, pick_id)
    if pick is None:
        abort(404)
    return pick


@inventory_bp.get("/picking/pick/<int:pick_id>")
@require_picking_reader
def picking_pick(pick_id: int):
    """One order's totes, entries and fix history. Only inventory operators see the fixes."""
    pick = _pick_or_404(pick_id)
    lines = pick_lines(pick)
    totes = (db.session.query(InvPickTote).filter_by(pick_id=pick.id)
             .order_by(InvPickTote.id).all())
    entries = (db.session.query(InvPickEntry).filter_by(pick_id=pick.id)
               .order_by(InvPickEntry.id).all())
    by_tote = {tote.id: [] for tote in totes}
    for entry in entries:
        by_tote.setdefault(entry.tote_id, []).append(entry)
    history = pick_history(pick)
    return render_inventory_page(
        "inventory/picking_pick.html", pick=pick, lines=lines, totes=totes,
        lensrentals=summary_lines(pick.event_cycle_id, pick.department_id)
        .get(pick.department_id, []),
        by_tote=by_tote, words={entry.id: entry_words(entry) for entry in entries},
        history=history, state=STATE_WORDS[pick_state(pick, lines)],
        names=names_for(row.performed_by_user_id for row in history),
        can_fix=is_inventory_operator(get_user_ctx()), page_token=secrets.token_hex(8))


def _fixed(pick_id: int, fix, anchor: str | None = None):
    """Run one fix, commit it, flash its words, and return to the order's page at `anchor`.

    The order page of a large pick is several screens long, so the fixer lands back
    on the entry or tote just changed rather than at the top.
    """
    back = redirect(url_for("inventory.picking_pick", pick_id=pick_id, _anchor=anchor))
    try:
        message = fix()
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return back
    db.session.commit()
    flash(message, "success")
    return back


def _entry_or_404(entry_id: int) -> InvPickEntry:
    entry = db.session.get(InvPickEntry, entry_id)
    if entry is None:
        abort(404)
    return entry


def _tote_pick_id(tote_id: int) -> int:
    tote = db.session.get(InvPickTote, tote_id)
    if tote is None:
        abort(404)
    return tote.pick_id


@inventory_bp.post("/picking/entry/<int:entry_id>/reduce")
@require_inventory_operator
def picking_entry_reduce(entry_id: int):
    quantity = request.form.get("quantity", type=int)
    return _fixed(_entry_or_404(entry_id).pick_id,
                  lambda: reduce_entry(entry_id, quantity or 0, admin_actor()),
                  f"entry-{entry_id}")


@inventory_bp.post("/picking/entry/<int:entry_id>/remove")
@require_inventory_operator
def picking_entry_remove(entry_id: int):
    entry = _entry_or_404(entry_id)
    return _fixed(entry.pick_id, lambda: remove_entry(entry_id, admin_actor()),
                  f"tote-{entry.tote_id}")


@inventory_bp.post("/picking/entry/<int:entry_id>/move")
@require_inventory_operator
def picking_entry_move(entry_id: int):
    tote_id = request.form.get("tote_id", type=int) or 0
    return _fixed(_entry_or_404(entry_id).pick_id,
                  lambda: move_entry(entry_id, tote_id, admin_actor()), f"entry-{entry_id}")


@inventory_bp.post("/picking/tote/<int:tote_id>/remove")
@require_inventory_operator
def picking_tote_remove(tote_id: int):
    return _fixed(_tote_pick_id(tote_id), lambda: remove_tote(tote_id, admin_actor()), "totes")


@inventory_bp.post("/picking/tote/<int:tote_id>/reprint")
@require_inventory_operator
def picking_tote_reprint(tote_id: int):
    """Queue one tote label. One page load queues at most one per tote."""
    return _fixed(_tote_pick_id(tote_id), lambda: reprint_tote(
        tote_id, admin_actor(), f"tote-fix-{tote_id}-{_page_token()}"), f"tote-{tote_id}")
