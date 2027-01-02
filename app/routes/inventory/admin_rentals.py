"""Rentals: vendor orders, their lines, and the assets received on each line."""
from flask import abort, flash, redirect, request, url_for

from app import db
from app.inventory.cards import default_event
from app.inventory.ledger import InventoryError
from app.inventory.labels import MAX_BATCH
from app.inventory.printing import fields_for_unit
from app.inventory.rentals import (
    MAX_EXPECTED, add_line, count_words, create_order, delete_line, delete_order, line_rows,
    lines_with_receipts, received_counts, set_closed, update_line, update_order,
)
from app.models import EventCycle, InvRentalLine, InvRentalOrder, InvUnit, SupplyItem
from app.models.constants import (
    INV_JOB_RENTED_UNIT, INV_RENTAL_SCAN_BOTH, INV_RENTAL_SCAN_SERIAL, INV_RENTAL_SCAN_TAG,
)
from app.routes import get_user_ctx

from . import inventory_bp
from .admin_labels import _batch_page, _Found
from .helpers import render_inventory_page, require_inventory_admin, require_inventory_operator

SCAN_WORDS = {INV_RENTAL_SCAN_TAG: "Vendor tag", INV_RENTAL_SCAN_SERIAL: "Serial",
              INV_RENTAL_SCAN_BOTH: "Vendor tag, then serial"}


def _order_or_404(order_id: int) -> InvRentalOrder:
    return db.session.get(InvRentalOrder, order_id) or abort(404)


def _line_or_404(line_id: int) -> InvRentalLine:
    return db.session.get(InvRentalLine, line_id) or abort(404)


def _count_texts(lines) -> dict[int, str]:
    counts = received_counts(line.id for line in lines)
    return {line.id: count_words(counts[line.id], line.expected_count) for line in lines}


@inventory_bp.get("/admin/rentals")
@require_inventory_operator
def rentals():
    orders = (db.session.query(InvRentalOrder)
              .order_by(InvRentalOrder.closed_at.isnot(None), InvRentalOrder.id.desc()).all())
    events = (db.session.query(EventCycle).filter_by(is_active=True)
              .order_by(EventCycle.sort_order, EventCycle.id).all())
    event = default_event()
    return render_inventory_page(
        "inventory/rentals.html", orders=orders, events=events,
        default_event_id=event.id if event else None,
        vendors=sorted({order.vendor_name for order in orders}),
        counts=_count_texts([line for order in orders for line in order.lines]))


@inventory_bp.post("/admin/rentals")
@require_inventory_admin
def create_rental():
    event = db.session.get(EventCycle, request.form.get("event_cycle_id", type=int) or 0)
    try:
        if event is None or not event.is_active:
            raise InventoryError("Pick an event.")
        order = create_order(event.id, request.form.get("vendor"), request.form.get("reference"),
                             request.form.get("notes"), get_user_ctx().user_id)
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return redirect(url_for("inventory.rentals"))
    db.session.commit()
    flash("Rental added. Now add what is coming.", "success")
    return redirect(url_for("inventory.rental_order", order_id=order.id))


@inventory_bp.get("/admin/rentals/<int:order_id>")
@require_inventory_operator
def rental_order(order_id: int):
    order = _order_or_404(order_id)
    items = (db.session.query(SupplyItem)
             .filter(SupplyItem.is_active.is_(True), SupplyItem.is_serialized.is_(True))
             .order_by(SupplyItem.item_name, SupplyItem.id).all())
    return render_inventory_page("inventory/rental_order.html", order=order, items=items,
                                 counts=_count_texts(order.lines), scan_words=SCAN_WORDS,
                                 used=lines_with_receipts(line.id for line in order.lines),
                                 max_expected=MAX_EXPECTED)


@inventory_bp.post("/admin/rentals/<int:order_id>/lines")
@require_inventory_admin
def add_rental_line(order_id: int):
    order = _order_or_404(order_id)
    item = db.session.get(SupplyItem, request.form.get("item_id", type=int) or 0)
    return _save(lambda: add_line(order, item, request.form.get("model"),
                                  request.form.get("expected_count", type=int),
                                  request.form.get("scan_mode")),
                 "Added. It is ready on the Receive station.", _to_order(order_id))


def _to_order(order_id: int):
    return redirect(url_for("inventory.rental_order", order_id=order_id))


def _save(change, message: str, back, done=None):
    """Run one edit and commit it. A refusal goes `back`; a save goes to `done` if given."""
    try:
        change()
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return back
    db.session.commit()
    flash(message, "success")
    return done or back


@inventory_bp.post("/admin/rentals/<int:order_id>/edit")
@require_inventory_admin
def edit_rental(order_id: int):
    order = _order_or_404(order_id)
    return _save(lambda: update_order(order, request.form.get("vendor"),
                                      request.form.get("reference"), request.form.get("notes")),
                 "Rental saved.", _to_order(order_id))


@inventory_bp.post("/admin/rentals/<int:order_id>/close")
@require_inventory_admin
def close_rental(order_id: int):
    """Close the order, or open it again when `closed` is 0."""
    order = _order_or_404(order_id)
    closed = request.form.get("closed") == "1"
    return _save(lambda: set_closed(order, closed),
                 "Closed. Scanners no longer list it." if closed else "Open again.",
                 _to_order(order_id))


@inventory_bp.post("/admin/rentals/<int:order_id>/delete")
@require_inventory_admin
def delete_rental(order_id: int):
    order = _order_or_404(order_id)
    return _save(lambda: delete_order(order), "Rental deleted.", _to_order(order_id),
                 done=redirect(url_for("inventory.rentals")))


@inventory_bp.post("/admin/rentals/lines/<int:line_id>/edit")
@require_inventory_admin
def edit_rental_line(line_id: int):
    """Save a line. The form leaves out the item once something was received on it."""
    line = _line_or_404(line_id)
    item = (db.session.get(SupplyItem, request.form.get("item_id", type=int) or 0)
            if "item_id" in request.form else line.item)
    return _save(lambda: update_line(line, item, request.form.get("model"),
                                     request.form.get("expected_count", type=int),
                                     request.form.get("scan_mode")),
                 "Line saved.", _to_order(line.order_id))


@inventory_bp.post("/admin/rentals/lines/<int:line_id>/delete")
@require_inventory_admin
def delete_rental_line(line_id: int):
    line = _line_or_404(line_id)
    return _save(lambda: delete_line(line), "Line deleted.", _to_order(line.order_id))


def _rows_context(line: InvRentalLine) -> dict:
    q = request.args.get("q", "").strip()[:64]
    return {"line": line, "q": q, "rows": line_rows(line, q),
            "count_text": _count_texts([line])[line.id]}


@inventory_bp.get("/admin/rentals/lines/<int:line_id>")
@require_inventory_operator
def rental_line(line_id: int):
    return render_inventory_page("inventory/rental_line.html", scan_words=SCAN_WORDS,
                                 **_rows_context(_line_or_404(line_id)))


@inventory_bp.get("/admin/rentals/lines/<int:line_id>/rows")
@require_inventory_operator
def rental_line_rows(line_id: int):
    """The count and table alone, for refreshing the line page in place."""
    return render_inventory_page("inventory/_rental_rows.html",
                                 **_rows_context(_line_or_404(line_id)))


@inventory_bp.post("/admin/rentals/lines/<int:line_id>/labels")
@require_inventory_operator
def print_rental_labels(line_id: int):
    """Show the ticked assets' labels on the batch page, where a person picks the printer."""
    line = _line_or_404(line_id)
    line_url = url_for("inventory.rental_line", line_id=line.id)
    ticked = set(request.form.getlist("unit_id", type=int))
    rows = [r for r in line_rows(line) if r["unit_id"] in ticked and r["code"]]
    if not rows:
        flash("Tick at least one asset.", "error")
        return redirect(line_url)
    found = [_Found(r["code"], INV_JOB_RENTED_UNIT, fields_for_unit(unit), unit=unit)
             for r in rows[:MAX_BATCH] for unit in [db.session.get(InvUnit, r["unit_id"])]]
    return _batch_page(found, overflow=[r["code"] for r in rows[MAX_BATCH:]],
                       back_url=line_url, back_label="Back to the rental")
