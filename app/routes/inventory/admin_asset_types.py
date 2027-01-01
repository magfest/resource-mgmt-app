"""Asset types: the kinds of asset, and the details each kind asks for."""
from flask import abort, flash, redirect, request, url_for
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app import db
from app.inventory.asset_types import (
    FIELD_TYPE_WORDS, MEASURE_MAX, NAME_MAX, NEW_FIELD_TYPES, OPTION_MAX, RETIRED_CODES,
    add_choice, add_field, add_type, listed_choices, listed_fields, move, save_choice,
    save_field, save_type,
)
from app.inventory.ledger import InventoryError
from app.models import (
    CONFIG_AUDIT_CREATE, CONFIG_AUDIT_UPDATE, InvField, InvFieldChoice, InvGearKind,
    InvUnitValue, SupplyItem,
)
from app.models.constants import INV_FIELD_CHOICE

from . import inventory_bp
from .helpers import render_inventory_page, require_inventory_admin

TYPE, FIELD, OPTION = "inv_asset_type", "inv_asset_field", "inv_asset_option"
STEPS = {"up": -1, "down": 1}


def _get_or_404(model, row_id: int):
    row = db.session.get(model, row_id)
    if row is None:
        abort(404)
    return row


def _field_or_404(field_id: int) -> InvField:
    field = _get_or_404(InvField, field_id)
    if field.code in RETIRED_CODES:
        abort(404)
    return field


def _option_or_404(option_id: int) -> InvFieldChoice:
    option = _get_or_404(InvFieldChoice, option_id)
    _field_or_404(option.field_id)
    return option


def _is_on() -> bool:
    return request.form.get("is_active") == "1"


def _type_state(kind: InvGearKind) -> dict:
    return {"name": kind.name, "is_active": kind.is_active}


def _field_state(field: InvField) -> dict:
    return {"name": field.name, "unit_label": field.unit_label, "is_active": field.is_active}


def _option_state(option: InvFieldChoice) -> dict:
    return {"label": option.label, "is_active": option.is_active}


def _log(entity: str, row_id: int, action: str, old: dict, new: dict) -> None:
    """Record what changed; nothing is recorded when nothing did."""
    # Imported here: app.routes.admin.helpers is circular at module level.
    from app.routes.admin.helpers import log_config_change
    changes = {key: {"old": old.get(key), "new": value}
               for key, value in new.items() if old.get(key) != value}
    if changes:
        log_config_change(entity, row_id, action, changes)


def _run(change, success: str | None) -> bool:
    """Run and commit a change, or flash why it was refused and save nothing."""
    try:
        change()
        db.session.commit()
    except InventoryError as error:
        db.session.rollback()
        flash(str(error), "error")
        return False
    except IntegrityError:
        db.session.rollback()
        flash("Someone else just changed this. Look at it again, then save.", "error")
        return False
    if success:
        flash(success, "success")
    return True


def _to_type(kind_id: int, field_id: int | None = None, edit: bool = True):
    """Return to the type's page, at the field just worked on."""
    if field_id is None:
        return redirect(url_for("inventory.asset_type", kind_id=kind_id))
    return redirect(url_for("inventory.asset_type", kind_id=kind_id,
                            edit=field_id if edit else None, _anchor=f"field-{field_id}"))


def _item_counts() -> dict[int, int]:
    return dict(db.session.query(SupplyItem.gear_kind_id, func.count(SupplyItem.id))
                .filter(SupplyItem.gear_kind_id.isnot(None))
                .group_by(SupplyItem.gear_kind_id).all())


@inventory_bp.get("/admin/asset-types")
@require_inventory_admin
def asset_types():
    kinds = (db.session.query(InvGearKind).options(selectinload(InvGearKind.fields))
             .order_by(InvGearKind.is_active.desc(), func.lower(InvGearKind.name)).all())
    rows = [{"kind": k, "fields": [f.name for f in listed_fields(k) if f.is_active]}
            for k in kinds]
    return render_inventory_page("inventory/asset_types.html", rows=rows,
                                 items=_item_counts(), name_max=NAME_MAX)


@inventory_bp.post("/admin/asset-types")
@require_inventory_admin
def create_asset_type():
    made = []

    def change():
        kind = add_type(request.form.get("name"))
        _log(TYPE, kind.id, CONFIG_AUDIT_CREATE, {}, _type_state(kind))
        made.append(kind.id)

    if _run(change, "Added the asset type. Now add the details it needs."):
        return _to_type(made[0])
    return redirect(url_for("inventory.asset_types"))


@inventory_bp.get("/admin/asset-types/<int:kind_id>")
@require_inventory_admin
def asset_type(kind_id: int):
    return _type_page(_get_or_404(InvGearKind, kind_id))


def _type_page(kind: InvGearKind, typed=None):
    """The type's page. `typed` refills the Add a detail form after a refusal."""
    fields = listed_fields(kind)
    used = dict(db.session.query(InvUnitValue.field_id, func.count(InvUnitValue.id))
                .filter(InvUnitValue.field_id.in_([f.id for f in fields]))
                .group_by(InvUnitValue.field_id).all())
    return render_inventory_page(
        "inventory/asset_type.html", kind=kind, typed=typed or {}, used=used,
        on=[f for f in fields if f.is_active], off=[f for f in fields if not f.is_active],
        options={f.id: listed_choices(f) for f in fields},
        items=(db.session.query(SupplyItem).filter_by(gear_kind_id=kind.id)
               .order_by(SupplyItem.item_name).all()),
        editing=request.args.get("edit", type=int), words=FIELD_TYPE_WORDS,
        new_types=NEW_FIELD_TYPES, name_max=NAME_MAX, option_max=OPTION_MAX,
        measure_max=MEASURE_MAX)


@inventory_bp.post("/admin/asset-types/<int:kind_id>")
@require_inventory_admin
def update_asset_type(kind_id: int):
    kind = _get_or_404(InvGearKind, kind_id)

    def change():
        old = _type_state(kind)
        save_type(kind, request.form.get("name"), _is_on())
        _log(TYPE, kind.id, CONFIG_AUDIT_UPDATE, old, _type_state(kind))

    _run(change, "Saved the asset type.")
    return _to_type(kind_id)


@inventory_bp.post("/admin/asset-types/<int:kind_id>/fields")
@require_inventory_admin
def create_asset_field(kind_id: int):
    kind = _get_or_404(InvGearKind, kind_id)
    made = []

    def change():
        options = [line for line in request.form.get("options", "").splitlines() if line.strip()]
        field = add_field(kind, request.form.get("name"), request.form.get("field_type"),
                          request.form.get("unit_label"), options)
        state = _field_state(field) | {"field_type": field.field_type}
        if field.field_type == INV_FIELD_CHOICE:
            state["options"] = [c.label for c in listed_choices(field)]
        _log(FIELD, field.id, CONFIG_AUDIT_CREATE, {}, state)
        made.append(field.id)

    if _run(change, "Added the detail."):
        return _to_type(kind_id, made[0], edit=False)
    return _type_page(_get_or_404(InvGearKind, kind_id), typed=request.form)


@inventory_bp.post("/admin/asset-types/fields/<int:field_id>")
@require_inventory_admin
def update_asset_field(field_id: int):
    field = _field_or_404(field_id)
    kind_id = field.gear_kind_id

    def change():
        old = _field_state(field)
        save_field(field, request.form.get("name"), request.form.get("unit_label"), _is_on())
        _log(FIELD, field.id, CONFIG_AUDIT_UPDATE, old, _field_state(field))

    saved = _run(change, "Saved the detail.")
    return _to_type(kind_id, field_id, edit=not saved)


def _move(row, siblings, word, entity: str, entity_id: int) -> None:
    """Move a row and log the new order of the rows in use, named by `word`."""
    step = STEPS.get(request.form.get("step", ""))
    if step is None:
        raise InventoryError("Move it up or down.")

    def order():
        return [word(s) for s in siblings() if s.is_active]

    old = order()
    move(row, siblings(), step)
    _log(entity, entity_id, CONFIG_AUDIT_UPDATE, {"order": old}, {"order": order()})


@inventory_bp.post("/admin/asset-types/fields/<int:field_id>/move")
@require_inventory_admin
def move_asset_field(field_id: int):
    field = _field_or_404(field_id)
    kind = field.gear_kind
    _run(lambda: _move(field, lambda: listed_fields(kind), lambda f: f.name, TYPE, kind.id), None)
    return _to_type(kind.id, field_id, edit=False)


@inventory_bp.post("/admin/asset-types/fields/<int:field_id>/options")
@require_inventory_admin
def create_asset_option(field_id: int):
    field = _field_or_404(field_id)
    if field.field_type != INV_FIELD_CHOICE:
        abort(404)
    kind_id = field.gear_kind_id

    def change():
        option = add_choice(field, request.form.get("label"))
        _log(OPTION, option.id, CONFIG_AUDIT_CREATE, {}, _option_state(option))

    _run(change, "Added the option.")
    return _to_type(kind_id, field_id)


@inventory_bp.post("/admin/asset-types/options/<int:option_id>")
@require_inventory_admin
def update_asset_option(option_id: int):
    option = _option_or_404(option_id)
    kind_id, field_id = option.field.gear_kind_id, option.field_id

    def change():
        old = _option_state(option)
        save_choice(option, request.form.get("label"), _is_on())
        _log(OPTION, option.id, CONFIG_AUDIT_UPDATE, old, _option_state(option))

    _run(change, "Saved the option.")
    return _to_type(kind_id, field_id)


@inventory_bp.post("/admin/asset-types/options/<int:option_id>/move")
@require_inventory_admin
def move_asset_option(option_id: int):
    option = _option_or_404(option_id)
    field = option.field
    _run(lambda: _move(option, lambda: listed_choices(field), lambda c: c.label, FIELD, field.id),
         None)
    return _to_type(field.gear_kind_id, field.id)
