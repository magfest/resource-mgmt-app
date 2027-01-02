"""One asset's page: read it, correct it, add a note or print its label."""
from flask import abort, flash, redirect, request, url_for

from app import db
from app.routes import get_user_ctx
from app.inventory.audit import (
    ACTION_ADD_CODE, ACTION_CONDITION, ACTION_FIELDS, ACTION_ITEM,
    ACTION_RETIRE_CODE,
    record_unit_change,
)
from app.inventory.asset_details import (
    owner_choices, owner_name, set_details, show_cost, show_purchase_date,
    typed_purchase_date,
)
from app.inventory.allocation import allocation_sentence, current_allocation
from app.inventory.checks import checked_serial, unit_code, unit_phrase
from app.inventory.ledger import (
    ASSET_NUMBER_KINDS, INV_CONDITIONS, InventoryError, add_identifier, replace_number,
    retire_identifier, set_condition,
)
from app.inventory.notes import NOTE_TYPE_WORDS, SOURCE_WORDS, add_note, unit_notes
from app.inventory.names import set_unit_name
from app.inventory.printing import (
    REPRINT_CURRENT_DETAILS, REPRINT_MODES, REPRINT_TODAY, REPRINT_ORIGINAL_DATE,
    local_day, local_when, picked_printer, printer_choices, reprint, reprint_options, unit_job_type,
)
from app.inventory.unit_fields import (
    details_line, offered_choices, parse_value, set_unit_value, unit_field_rows,
)
from app.inventory.last_check import last_seen_dates
from app.inventory.unit_station import give_unit_number, number_refusal
from app.models import InvField, InvFlag, InvUnit, InvUnitIdentifier, SupplyItem
from app.inventory.history import CONDITION_WORDS, COST_KEY
from app.inventory.people import actor_name, names_for
from app.inventory.history import unit_history
from app.inventory.unit_about import (
    added_line, check_line, detail_groups, placed_line, type_heading, where_sentence,
)
from app.models.constants import (
    INV_CONDITION_FOUND, INV_CONDITION_IN_SERVICE, INV_CONDITION_LOST, INV_CONDITION_REPAIR,
    INV_CONDITION_RETIRED, INV_FIELD_BOOL, INV_FIELD_CHOICE, INV_FIELD_NUMBER,
    INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAC, INV_IDENT_MAGFEST_TAG, INV_IDENT_SERIAL,
    INV_IDENT_VENDOR_TAG,
)
from . import inventory_bp
from .admin_flags import flag_rows
from .helpers import (
    admin_actor, is_inventory_admin, note_types_for, render_inventory_page,
    require_inventory_admin, require_inventory_operator,
)

HISTORY_SHOWN = 10
CONDITION_PILLS = {INV_CONDITION_IN_SERVICE: "pill-approved", INV_CONDITION_REPAIR: "pill-warning",
                   INV_CONDITION_LOST: "pill-rejected", INV_CONDITION_FOUND: "pill-warning", INV_CONDITION_RETIRED: "pill-draft"}
IDENTIFIER_KINDS = ((INV_IDENT_MAGFEST_TAG, "Asset tag"), (INV_IDENT_FESTOPS_LABEL, "Label"),
                    (INV_IDENT_VENDOR_TAG, "Vendor tag"), (INV_IDENT_SERIAL, "Serial number"),
                    (INV_IDENT_MAC, "MAC address"))
KIND_WORDS = dict(IDENTIFIER_KINDS)
REPRINT_WORDS = {REPRINT_CURRENT_DETAILS: "Print the current details",
                 REPRINT_TODAY: "Reprint, dated today",
                 REPRINT_ORIGINAL_DATE: "Reprint, original date"}


def _unit_or_404(unit_id: int) -> InvUnit:
    unit = db.session.get(InvUnit, unit_id)
    if unit is None:
        abort(404)
    return unit


def _print_modes(options: dict) -> list[str]:
    modes = [REPRINT_CURRENT_DETAILS]
    if options["quick_reprint"]:
        extra = [REPRINT_TODAY, REPRINT_ORIGINAL_DATE]
        modes = modes + extra if options["details_changed"] else extra + modes
    return modes


def selectable_items() -> list[SupplyItem]:
    return (db.session.query(SupplyItem)
            .filter(SupplyItem.is_active.is_(True), SupplyItem.is_serialized.is_(True))
            .order_by(SupplyItem.item_name).all())


@inventory_bp.get("/admin/units/<int:unit_id>")
@require_inventory_operator
def unit_page(unit_id: int):
    unit = _unit_or_404(unit_id)
    user_ctx = get_user_ctx()
    is_admin = is_inventory_admin(user_ctx)
    tab = request.args.get("tab")
    context = {"unit": unit, "number": unit_code(unit), "editing": is_admin and tab == "edit",
               "section": tab if tab in ("notes", "history") else None,
               "note_types": note_types_for(user_ctx), "note_type_words": NOTE_TYPE_WORDS,
               "condition_pills": CONDITION_PILLS, "condition_words": CONDITION_WORDS}
    options = reprint_options(unit)
    context.update(print_modes=[(m, REPRINT_WORDS[m]) for m in _print_modes(options)],
                   print_options=options, printer_choices=printer_choices([unit_job_type(unit)]))
    if context["editing"]:
        owners = owner_choices()
        if unit.owner_department is not None and unit.owner_department not in owners:
            owners.append(unit.owner_department)
        context.update(
            owners=owners, cost=show_cost(unit.purchase_cost_cents),
            purchase_date=typed_purchase_date(unit.purchase_date),
            identifiers=sorted(unit.identifiers, key=lambda i: (i.retired_at is not None, i.id)),
            kind_words=KIND_WORDS, kinds=IDENTIFIER_KINDS, conditions=INV_CONDITIONS,
            items=selectable_items(), retired_condition=INV_CONDITION_RETIRED,
            field_inputs=[field_input(field, text) | {"heading": type_heading(unit, field)}
                          for field, text in unit_field_rows(unit)], has_gear_kind=unit.item.gear_kind is not None,
            can_give_number=_can_give_number(unit))

    flags = (db.session.query(InvFlag).filter(InvFlag.unit_id == unit.id)
             .order_by(InvFlag.created_at.desc(), InvFlag.id.desc()).all())
    open_rows = [r for r in flag_rows(flags) if r["flag"].resolved_at is None]
    notes = unit_notes(unit.id)
    names = names_for(n.created_by_user_id for n in notes)
    note_views = [{"badge": SOURCE_WORDS.get(n.source) or NOTE_TYPE_WORDS.get(n.note_type, n.note_type),
                   "body": n.body,
                   "byline": (f"{local_when(n.created_at)} \u00b7 "
                              f"{actor_name(n.created_by_user_id, None, names)}")
                   if n.source not in SOURCE_WORDS else None}
                  for n in notes]
    history = [{"stamp": local_when(line.at), "who": line.who, "text": line.text, "note": line.note}
               for line in unit_history(unit, show_cost=is_admin)]
    kind = unit.item.gear_kind
    kind_name = kind.name if kind else ""
    # A Supply item that holds one kind of gear often shares its asset type's name.
    if kind_name.strip().casefold() == unit.item.item_name.strip().casefold():
        kind_name = ""
    subline = " \u00b7 ".join(part for part in (unit.item.item_name, kind_name,
                                               details_line(unit)) if part)
    seen = last_seen_dates([unit.id]).get(unit.id)
    context.update(
        subline=subline, check=check_line(unit),
        added=added_line(unit), last_seen=local_day(seen) if seen else None,
        open_flags=len(open_rows), allocation=allocation_sentence(unit),
        where=where_sentence(unit), placed=placed_line(unit),
        owner=owner_name(unit), details=detail_groups(unit, is_admin),
        history_shown=HISTORY_SHOWN,
        notes=note_views, open_rows=open_rows, history=history)
    return render_inventory_page("inventory/unit.html", **context)


def _can_give_number(unit: InvUnit) -> bool:
    return number_refusal(unit) is None


def field_input(field, text: str) -> dict:
    """One asset type field with the text its form control starts on."""
    number = field.field_type == INV_FIELD_NUMBER
    value = text
    if number and field.unit_label and text.endswith(f" {field.unit_label}"):
        value = text[: -len(field.unit_label) - 1]
    return {"field": field, "value": value,
            "choices": (offered_choices(field, text)
                        if field.field_type == INV_FIELD_CHOICE else []),
            "is_choice": field.field_type == INV_FIELD_CHOICE,
            "is_bool": field.field_type == INV_FIELD_BOOL, "is_number": number}


def _back(unit: InvUnit, tab: str | None = None):
    """Return to the asset page, its edit form, or its notes."""
    if tab == "notes":
        return redirect(url_for("inventory.unit_page", unit_id=unit.id, _anchor="notes"))
    return redirect(url_for("inventory.unit_page", unit_id=unit.id, tab=tab))


def _active_codes(unit: InvUnit) -> list[str]:
    # Queried, not read from unit.identifiers, which may be loaded and stale.
    rows = (db.session.query(InvUnitIdentifier)
            .filter(InvUnitIdentifier.unit_id == unit.id, InvUnitIdentifier.retired_at.is_(None))
            .order_by(InvUnitIdentifier.id).all())
    return [f"{KIND_WORDS.get(i.kind, i.kind)} {i.value}" for i in rows]


def _snapshot(unit: InvUnit) -> dict:
    """What the Changes table compares. Fields are keyed by id; two may share a name."""
    snap = {"codes": _active_codes(unit), "condition": unit.condition,
            "item": unit.item.item_name, "name": unit.name or "",
            "owner": owner_name(unit) or "", "Model": unit.model or "",
            "Manufacturer": unit.manufacturer or "",
            "Purchase date": show_purchase_date(unit.purchase_date),
            COST_KEY: show_cost(unit.purchase_cost_cents)}
    for field, text in unit_field_rows(unit):
        snap[field.id] = text
    return snap


def _changes(before: dict, after: dict) -> dict:
    """What differs, under the names History shows. Details in use are named first."""
    fields = {key: db.session.get(InvField, key)
              for key in {**before, **after} if isinstance(key, int)}
    changes = {}
    for key in sorted({**before, **after},
                      key=lambda key: key in fields and not fields[key].is_active):
        old, new = before.get(key, ""), after.get(key, "")
        if old == new:
            continue
        word = fields[key].name if key in fields else key
        while word in changes:
            word += " (earlier)"
        changes[word] = {"old": old, "new": new}
    return changes


def _audited(action, unit: InvUnit, audit_action: str):
    """Run a correction and record what it changed; nothing is recorded if nothing changed."""
    def run():
        before = _snapshot(unit)
        action()
        db.session.expire(unit, ["item"])
        changes = _changes(before, _snapshot(unit))
        if changes:
            record_unit_change(unit.id, audit_action, changes, admin_actor().user_id)
    return run


def _commit_or_flash(action, success: str, unit: InvUnit, tab: str | None = None,
                     error_tab: str | None = "edit"):
    try:
        action()
    except InventoryError as error:
        db.session.rollback()
        flash(str(error), "error")
        return _back(unit, tab=error_tab)
    db.session.commit()
    flash(success, "success")
    return _back(unit, tab=tab)


@inventory_bp.post("/admin/units/<int:unit_id>/identifiers")
@require_inventory_admin
def unit_add_identifier(unit_id: int):
    unit = _unit_or_404(unit_id)
    kind = request.form.get("kind", "")
    value = request.form.get("value", "")

    def add():
        if kind not in KIND_WORDS:
            raise InventoryError("Pick what kind of number this is.")
        if kind in ASSET_NUMBER_KINDS:
            # A new tag retires the old tag, and a new A label the old A code; neither
            # touches the other.
            replace_number(unit, kind, value, admin_actor())
        elif kind == INV_IDENT_SERIAL:
            add_identifier(unit, kind, checked_serial(unit, value))
        else:
            add_identifier(unit, kind, value.strip())

    return _commit_or_flash(_audited(add, unit, ACTION_ADD_CODE), "Number saved.", unit)


@inventory_bp.post("/admin/units/<int:unit_id>/identifiers/<int:identifier_id>/retire")
@require_inventory_admin
def unit_retire_identifier(unit_id: int, identifier_id: int):
    unit = _unit_or_404(unit_id)
    identifier = db.session.get(InvUnitIdentifier, identifier_id)
    if identifier is None or identifier.unit_id != unit.id:
        abort(404)
    return _commit_or_flash(_audited(lambda: retire_identifier(identifier), unit, ACTION_RETIRE_CODE),
                            "Number retired.", unit)


@inventory_bp.post("/admin/units/<int:unit_id>/condition")
@require_inventory_admin
def unit_set_condition(unit_id: int):
    unit = _unit_or_404(unit_id)
    condition = request.form.get("condition", "")
    return _commit_or_flash(_audited(lambda: set_condition(unit, condition), unit, ACTION_CONDITION),
                            "Condition saved.", unit)


@inventory_bp.post("/admin/units/<int:unit_id>/item")
@require_inventory_admin
def unit_set_item(unit_id: int):
    unit = _unit_or_404(unit_id)
    item = db.session.get(SupplyItem, request.form.get("item_id", type=int) or 0)

    def change():
        if item is None or not item.is_active or not item.is_serialized:
            raise InventoryError("Pick an active item that is tracked as assets.")
        if item.id != unit.item_id and unit.rental_line_id is not None:
            raise InventoryError("This asset is on a rental, so its item cannot change.")
        if item.id != unit.item_id and current_allocation(unit.id) is not None:
            raise InventoryError(f"{unit_phrase(unit)} is allocated. "
                                 f"Release it before changing its item.")
        unit.item_id = item.id
        db.session.flush()

    return _commit_or_flash(_audited(change, unit, ACTION_ITEM), "Item changed.", unit)


@inventory_bp.post("/admin/units/<int:unit_id>/details")
@require_inventory_admin
def unit_set_details(unit_id: int):
    unit = _unit_or_404(unit_id)
    rows = unit_field_rows(unit)
    raws = {field.id: request.form.get(f"field_{field.id}") for field, _ in rows
            if f"field_{field.id}" in request.form}

    def change():
        held = {value.field_id: value for value in unit.values}
        # Parse every field before writing any, so one bad value saves nothing.
        for field, _ in rows:
            if field.id in raws:
                parse_value(field, raws[field.id], held=held.get(field.id))
        set_details(unit, request.form, with_cost=True)
        set_unit_name(unit, request.form.get("name"))
        for field, _ in rows:
            if field.id in raws:
                set_unit_value(unit, field, raws[field.id])
        db.session.flush()

    return _commit_or_flash(_audited(change, unit, ACTION_FIELDS), "Details saved.", unit)


@inventory_bp.post("/admin/units/<int:unit_id>/notes")
@require_inventory_operator
def unit_add_note(unit_id: int):
    unit = _unit_or_404(unit_id)
    user_ctx = get_user_ctx()
    note_type = request.form.get("note_type", "")

    def add():
        if note_type not in note_types_for(user_ctx):
            raise InventoryError("You cannot add that kind of note.")
        add_note(unit, note_type, request.form.get("body"), user_ctx.user_id)

    # An error goes to the top of the page, where its message shows.
    return _commit_or_flash(add, "Note added.", unit, tab="notes", error_tab=None)


@inventory_bp.post("/admin/units/<int:unit_id>/give-number")
@require_inventory_admin
def unit_give_number(unit_id: int):
    """Give a unit with no A code a new one, then queue its label."""
    unit = _unit_or_404(unit_id)
    added = []

    def give():
        added.append(give_unit_number(unit))

    try:
        _audited(give, unit, ACTION_ADD_CODE)()
    except InventoryError as error:
        db.session.rollback()
        flash(str(error), "error")
        return _back(unit, tab="edit")
    # The number is saved first, so a missing printer route does not cost the unit its number.
    db.session.commit()
    code = added[0]
    try:
        reprint(unit, REPRINT_CURRENT_DETAILS, admin_actor())
    except InventoryError as error:
        db.session.rollback()
        flash(f"{code} added, but the label could not be sent. {error}", "error")
        return _back(unit, tab="edit")
    db.session.commit()
    flash(f"{code} added and sent to the printer.", "success")
    return _back(unit)


@inventory_bp.post("/admin/units/<int:unit_id>/print")
@require_inventory_operator
def unit_print(unit_id: int):
    unit = _unit_or_404(unit_id)
    mode = request.form.get("mode", "")
    if mode not in REPRINT_MODES:
        flash("Pick how to print the label.", "error")
        return _back(unit)
    return _commit_or_flash(
        lambda: reprint(unit, mode, admin_actor(), printer=picked_printer(
            request.form.get("printer_id"), [unit_job_type(unit)])),
                            "Label sent to the print queue.", unit, error_tab=None)
