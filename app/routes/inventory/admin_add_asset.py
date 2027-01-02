"""The Add an asset page."""
import secrets

from flask import flash, redirect, request, url_for

from app import db
from app.inventory.add_asset import add_asset
from app.inventory.asset_details import owner_choices, show_cost, typed_purchase_date
from app.inventory.receipts import run_once
from app.inventory.unit_about import kind_heading
from app.inventory.unit_fields import active_fields, display_value
from app.models import InvModelDefault, InvUnit
from app.routes import get_user_ctx

from . import inventory_bp
from .admin_asset_list import place_options
from .admin_units import field_input, selectable_items
from .helpers import (
    admin_actor, is_inventory_admin, render_inventory_page, require_inventory_operator,
)

_TOKEN_MAX = 32


def _token() -> str:
    token = request.form.get("page_token", "")
    return token if token.isascii() and token.isalnum() and len(token) <= _TOKEN_MAX else ""


def _default_texts(item) -> dict[int, str]:
    """What each box of the item's asset type starts on. A turned-off option is not offered."""
    if item is None or item.gear_kind is None:
        return {}
    held = {d.field_id: d for d in
            db.session.query(InvModelDefault).filter_by(item_id=item.id).all()
            if d.choice is None or d.choice.is_active}
    return {f.id: field_input(f, display_value(f, held.get(f.id)))["value"]
            for f in active_fields(item.gear_kind)}


def _field_inputs(item, typed, shown_item) -> list[dict]:
    """The item's own boxes. A default left alone gives way to the new item's default."""
    defaults, before = _default_texts(item), _default_texts(shown_item)
    inputs = []
    for field in active_fields(item.gear_kind) if item is not None else []:
        text = typed.get(f"field_{field.id}")
        if text is None or (shown_item is not item and text == before.get(field.id)):
            text = defaults[field.id]
        inputs.append(field_input(field, text))
    return inputs


def _page(typed, token=None, shown_item=None, problem=None, already=None):
    """Render the form holding `typed`, a mapping of box names to text."""
    items = selectable_items()
    by_id = {str(i.id): i for i in items}
    item = by_id.get(typed.get("item_id"))
    with_cost = is_inventory_admin(get_user_ctx())
    return render_inventory_page(
        "inventory/asset_new.html", items=items, item=item, typed=typed,
        owners=owner_choices(), places=place_options(), with_cost=with_cost,
        field_inputs=_field_inputs(item, typed, by_id.get(shown_item, item)),
        type_line=kind_heading(item.gear_kind) if item and item.gear_kind else None,
        page_token=token or secrets.token_hex(8), problem=problem, already=already)


def _typed_from(unit: InvUnit) -> dict:
    """What "Save and add another" carries over: everything that is not about one piece."""
    return {"item_id": str(unit.item_id), "model": unit.model or "",
            "owner_department_id": str(unit.owner_department_id or ""),
            "manufacturer": unit.manufacturer or "",
            "purchase_date": typed_purchase_date(unit.purchase_date),
            "purchase_cost": show_cost(unit.purchase_cost_cents),
            "place_id": str(unit.current_container_id or "")}


@inventory_bp.get("/admin/units/new")
@require_inventory_operator
def asset_new():
    """A blank form, one for an item, or one like an asset just added."""
    unit = db.session.get(InvUnit, request.args.get("like", 0, type=int))
    typed = _typed_from(unit) if unit else {"item_id": request.args.get("item_id", "")}
    typed["print_label"] = request.args.get("print_label", "")
    return _page(typed)


@inventory_bp.post("/admin/units/new")
@require_inventory_operator
def asset_create():
    form, token = request.form, _token()
    shown = form.get("shown_item", "")
    if form.get("choose_item"):
        return _page(form, token, shown)
    item = next((i for i in selectable_items() if str(i.id) == form.get("item_id")), None)
    if item is not None and shown != form["item_id"] and active_fields(item.gear_kind):
        return _page(form, token, shown,
                     problem=f"{item.item_name} has more details to fill in. "
                             "Look them over, then save.")
    made = []

    def add() -> dict:
        made.append(add_asset(form, admin_actor(),
                              with_cost=is_inventory_admin(get_user_ctx())))
        return made[0]

    answer = run_once(f"add-asset-{token}" if token else "", add)
    if not answer["ok"]:
        return _page(form, token, shown, problem=answer["message"],
                     already=answer.get("already"))
    if not made:
        flash(f"That form was already saved as {answer['code']}, so nothing new was made.",
              "warning")
    else:
        label = " and sent its label to the print queue" if form.get("print_label") else ""
        flash(f"Added {answer['code']}{label}.", "success")
    if form.get("another"):
        return redirect(url_for("inventory.asset_new", like=answer["unit_id"],
                                print_label=form.get("print_label") or None))
    return redirect(url_for("inventory.unit_page", unit_id=answer["unit_id"]))
