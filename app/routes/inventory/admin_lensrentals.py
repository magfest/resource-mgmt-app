"""LensRentals pages: upload a saved manifest, check its boxes, and fix an order by hand."""
from flask import abort, current_app, flash, redirect, request, url_for
from sqlalchemy.exc import IntegrityError

from app import db
from app.inventory import lensrentals as lr
from app.inventory.cards import default_event
from app.inventory.csv_export import csv_response
from app.inventory.ledger import InventoryError
from app.inventory.lr_manifest import (
    UNKNOWN_LAYOUT, Manifest, from_json, parse_manifest, to_json,
)
from app.inventory.people import actor_name, names_for
from app.inventory.printing import local_when
from app.models import Department, EventCycle, InvLrBox, InvLrOrder
from app.routes import get_user_ctx

from . import inventory_bp
from .helpers import (
    admin_actor, render_inventory_page, require_inventory_admin, require_inventory_operator,
)

MAX_FILE_BYTES = 1_000_000
RACED = "Someone else just saved the same order or box. Nothing was saved. Try again."


def _order_or_404(order_id: int) -> InvLrOrder:
    return db.session.get(InvLrOrder, order_id) or abort(404)


def _box_or_404(box_id: int) -> InvLrBox:
    return db.session.get(InvLrBox, box_id) or abort(404)


def _to_list():
    return redirect(url_for("inventory.lensrentals"))


def _to_order(order_id: int):
    return redirect(url_for("inventory.lr_order", order_id=order_id))


def _saved(change) -> bool:
    """Run one change and commit it. A refusal is flashed and saves nothing."""
    try:
        change()
        db.session.commit()
    except (InventoryError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, InventoryError) else RACED, "error")
        return False
    return True


def _choices() -> dict:
    """The events and departments an order can belong to."""
    event = default_event()
    return {"events": (db.session.query(EventCycle).filter_by(is_active=True)
                       .order_by(EventCycle.sort_order, EventCycle.id).all()),
            "departments": (db.session.query(Department).filter_by(is_active=True)
                            .order_by(Department.name).all()),
            "default_event_id": event.id if event else None}


@inventory_bp.get("/admin/lensrentals")
@require_inventory_operator
def lensrentals():
    orders = db.session.query(InvLrOrder).order_by(InvLrOrder.id.desc()).all()
    counts = lr.box_counts(order.id for order in orders)
    return render_inventory_page(
        "inventory/lensrentals.html", orders=orders,
        counts={order_id: lr.count_words(*count) for order_id, count in counts.items()},
        **_choices())


@inventory_bp.post("/admin/lensrentals")
@require_inventory_admin
def lr_create():
    made = []
    if not _saved(lambda: made.append(lr.create_order(
            request.form.get("event_cycle_id", type=int),
            request.form.get("department_id", type=int), request.form.get("order_number"),
            request.form.get("notes"), get_user_ctx().user_id))):
        return _to_list()
    flash("Order added. Now add its boxes.", "success")
    return _to_order(made[0].id)


def _preview_page(manifest):
    """Show what saving would do. The form carries the boxes read, never the file."""
    return render_inventory_page(
        "inventory/lensrentals_preview.html", manifest=manifest, plan=lr.plan_upload(manifest),
        carried=to_json(manifest), pieces=sum(len(box.pieces) for box in manifest.boxes),
        chosen_event=request.form.get("event_cycle_id", type=int),
        chosen_department=request.form.get("department_id", type=int), **_choices())


def _read_upload() -> Manifest:
    """Read the uploaded page, or refuse it.

    The page holds the saver's email and session token. Crash reports include local
    variables, so the page stays in this function and its errors are not re-raised.
    """
    upload = request.files.get("file")
    if not upload or not upload.filename:
        raise InventoryError("Choose the saved page first.")
    try:
        data = upload.read(MAX_FILE_BYTES + 1)
        if len(data) <= MAX_FILE_BYTES:
            return parse_manifest(data.decode("utf-8", errors="replace"))
    except InventoryError:
        raise
    except Exception as exc:
        # Only the type: the message or traceback could quote the page.
        current_app.logger.error("Could not read a LensRentals page: %s", type(exc).__name__)
        raise InventoryError(UNKNOWN_LAYOUT) from None
    raise InventoryError("The file is larger than 1 MB. Choose the .html file.")


@inventory_bp.post("/admin/lensrentals/preview")
@require_inventory_admin
def lr_preview():
    try:
        return _preview_page(_read_upload())
    except InventoryError as exc:
        flash(str(exc), "error")
        return _to_list()


@inventory_bp.post("/admin/lensrentals/save")
@require_inventory_admin
def lr_save():
    try:
        manifest = from_json(request.form.get("manifest"))
    except InventoryError as exc:
        flash(str(exc), "error")
        return _to_list()
    made = []
    if not _saved(lambda: made.append(lr.apply_upload(
            manifest, request.form.get("event_cycle_id", type=int),
            request.form.get("department_id", type=int), get_user_ctx().user_id))):
        try:
            return _preview_page(manifest)
        except InventoryError:
            # The refusal already shown also stops the preview, such as a box on another order.
            return _to_list()
    flash("Saved. Boxes can be scanned in now.", "success")
    return _to_order(made[0].id)


def _boxes_context(order: InvLrOrder) -> dict:
    names = names_for(box.received_by_user_id for box in order.boxes)
    return {"order": order, "count_text": lr.count_words(*lr.box_counts([order.id])[order.id]),
            "boxes": [{
                "box": box, "pieces": lr.pieces(box),
                "received": local_when(box.received_at) if box.received_at else None,
                "who": actor_name(box.received_by_user_id, box.received_shift, names)}
                for box in order.boxes]}


@inventory_bp.get("/admin/lensrentals/<int:order_id>")
@require_inventory_operator
def lr_order(order_id: int):
    return render_inventory_page("inventory/lensrentals_order.html", **_choices(),
                                 **_boxes_context(_order_or_404(order_id)))


@inventory_bp.get("/admin/lensrentals/<int:order_id>/boxes")
@require_inventory_operator
def lr_order_boxes(order_id: int):
    """The count and boxes alone, for refreshing the order page in place."""
    return render_inventory_page("inventory/_lr_boxes.html",
                                 **_boxes_context(_order_or_404(order_id)))


@inventory_bp.get("/admin/lensrentals/<int:order_id>/gear.csv")
@require_inventory_operator
def lr_order_csv(order_id: int):
    order = _order_or_404(order_id)
    return csv_response(f"lensrentals-{order.id}.csv" if not order.order_number.isalnum()
                        else f"lensrentals-{order.order_number}.csv",
                        lr.GEAR_HEADER, lr.gear_rows([order]))


@inventory_bp.post("/admin/lensrentals/<int:order_id>/edit")
@require_inventory_admin
def lr_edit(order_id: int):
    order = _order_or_404(order_id)
    if _saved(lambda: lr.update_order(order, request.form.get("event_cycle_id", type=int),
                                      request.form.get("department_id", type=int),
                                      request.form.get("notes"), get_user_ctx().user_id)):
        flash("Order saved.", "success")
    return _to_order(order_id)


@inventory_bp.post("/admin/lensrentals/<int:order_id>/delete")
@require_inventory_admin
def lr_delete(order_id: int):
    order = _order_or_404(order_id)
    if not _saved(lambda: lr.delete_order(order, get_user_ctx().user_id)):
        return _to_order(order_id)
    flash("Order deleted.", "success")
    return _to_list()


@inventory_bp.post("/admin/lensrentals/<int:order_id>/mark")
@require_inventory_admin
def lr_mark(order_id: int):
    """Mark one box as here or not here, for a label that cannot be scanned."""
    here = "here" in request.form
    box = _box_or_404(request.form.get("here" if here else "not_here", type=int) or 0)
    if box.order_id != order_id:
        abort(404)
    if _saved(lambda: lr.set_received(box, here, admin_actor())):
        flash(f"Box {box.box_number} is marked as {'here' if here else 'not here yet'}.", "success")
    return _to_order(order_id)


@inventory_bp.post("/admin/lensrentals/<int:order_id>/boxes")
@require_inventory_admin
def lr_add_box(order_id: int):
    order = _order_or_404(order_id)
    if _saved(lambda: lr.add_box(order, request.form.get("box_number", type=int),
                                 request.form.get("tracking"), request.form.get("notes"))):
        flash("Box added.", "success")
    return _to_order(order_id)


@inventory_bp.post("/admin/lensrentals/boxes/<int:box_id>/edit")
@require_inventory_admin
def lr_edit_box(box_id: int):
    box = _box_or_404(box_id)
    order_id = box.order_id
    if _saved(lambda: lr.update_box(box, request.form.get("box_number", type=int),
                                    request.form.get("tracking"), request.form.get("notes"))):
        flash("Box saved.", "success")
    return _to_order(order_id)


@inventory_bp.post("/admin/lensrentals/boxes/<int:box_id>/delete")
@require_inventory_admin
def lr_delete_box(box_id: int):
    box = _box_or_404(box_id)
    order_id = box.order_id
    if _saved(lambda: lr.delete_box(box)):
        flash("Box deleted.", "success")
    return _to_order(order_id)
