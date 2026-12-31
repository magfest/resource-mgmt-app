"""Rentals: vendor orders, their lines, and the assets received on each line."""
from flask import abort, flash, redirect, request, url_for

from app import db
from app.inventory.cards import default_event
from app.inventory.ledger import InventoryError
from app.inventory.rentals import (
    MAX_EXPECTED, add_line, count_words, create_order, line_rows, received_counts,
)
from app.models import EventCycle, InvRentalLine, InvRentalOrder, SupplyItem
from app.models.constants import (
    INV_RENTAL_SCAN_BOTH, INV_RENTAL_SCAN_SERIAL, INV_RENTAL_SCAN_TAG,
)
from app.routes import get_user_ctx

from . import inventory_bp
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
                                 max_expected=MAX_EXPECTED)


@inventory_bp.post("/admin/rentals/<int:order_id>/lines")
@require_inventory_admin
def add_rental_line(order_id: int):
    order = _order_or_404(order_id)
    back = redirect(url_for("inventory.rental_order", order_id=order.id))
    item = db.session.get(SupplyItem, request.form.get("item_id", type=int) or 0)
    try:
        add_line(order, item, request.form.get("model"),
                 request.form.get("expected_count", type=int), request.form.get("scan_mode"))
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return back
    db.session.commit()
    flash("Added. It is ready on the Receive station.", "success")
    return back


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
