"""List things still wearing an old label, and queue their new labels.

A row leaves the list when its new code is first scanned; relabel_note in
app/inventory/labels.py marks the old labels replaced. Retired assets and
inactive containers and items are left off, since nobody relabels them.
"""
import secrets
from dataclasses import dataclass, field

from flask import flash, redirect, request, url_for

from app import db
from app.inventory.ledger import InventoryError
from app.inventory.printing import unit_number
from app.inventory.tree import display_name
from app.models import InvContainer, InvLabelAlias, InvUnit, SupplyItem
from app.models.constants import (
    INV_ALIAS_TAG, INV_CODE_ENTITY_CONTAINER, INV_CODE_ENTITY_UNIT, INV_CONDITION_RETIRED,
)

from . import inventory_bp
from .admin_labels import find_label, send_labels
from .helpers import render_inventory_page, require_inventory_admin, require_inventory_operator

GROUPS = ("Containers", "Places", "Assets", "Items")


@dataclass
class RelabelRow:
    group: str
    code: str | None
    name: str
    where: str
    old: list[str] = field(default_factory=list)


def _row(entity_type: str, entity_id: int) -> RelabelRow | None:
    """Describe one thing with old labels, or None when it no longer needs a label."""
    if entity_type == INV_CODE_ENTITY_CONTAINER:
        box = db.session.get(InvContainer, entity_id)
        if box is None or not box.is_active:
            return None
        return RelabelRow("Places" if box.kind.is_fixed else "Containers", box.label_code,
                          box.name or box.kind.name,
                          display_name(box.parent) if box.parent else "")
    if entity_type == INV_CODE_ENTITY_UNIT:
        unit = db.session.get(InvUnit, entity_id)
        if unit is None or unit.condition == INV_CONDITION_RETIRED:
            return None
        where = unit.current_container
        return RelabelRow("Assets", unit_number(unit), unit.name or unit.item.item_name,
                          display_name(where) if where else "")
    item = db.session.get(SupplyItem, entity_id)
    if item is None or not item.is_active:
        return None
    return RelabelRow("Items", item.label_code, item.item_name, "")


def relabel_rows() -> dict[str, list[RelabelRow]]:
    """Rows by group, one per thing however many old labels it has. Reads only."""
    rows: dict[tuple[str, int], RelabelRow | None] = {}
    aliases = (db.session.query(InvLabelAlias).filter(InvLabelAlias.relabeled_at.is_(None))
               .order_by(InvLabelAlias.old_code))
    for alias in aliases:
        key = (alias.entity_type, alias.entity_id)
        if key not in rows:
            rows[key] = _row(*key)
        if rows[key] is not None:
            old = alias.old_code
            rows[key].old.append(f"Tag {old}" if alias.old_kind == INV_ALIAS_TAG else old)
    grouped = {group: [] for group in GROUPS}
    for row in rows.values():
        if row is not None:
            grouped[row.group].append(row)
    for group in grouped.values():
        group.sort(key=lambda r: r.code or "")
    return grouped


@inventory_bp.get("/admin/labels/relabel")
@require_inventory_operator
def relabel():
    grouped = relabel_rows()
    return render_inventory_page("inventory/relabel.html", grouped=grouped,
                                 total=sum(len(rows) for rows in grouped.values()),
                                 send_token=secrets.token_hex(8))


@inventory_bp.post("/admin/labels/relabel/queue")
@require_inventory_admin
def relabel_queue():
    """Queue new labels for the checked rows, or every row with all=1."""
    listed = [r.code for rows in relabel_rows().values() for r in rows if r.code]
    wanted = set(request.form.getlist("code"))
    codes = listed if request.form.get("all") == "1" else [c for c in listed if c in wanted]
    found = [hit for hit in (find_label(code) for code in codes) if hit is not None]
    if not found:
        flash("Nothing to queue. Tick the labels to print.", "error")
        return redirect(url_for("inventory.relabel"))
    try:
        send_labels(found)
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return redirect(url_for("inventory.relabel"))
    db.session.commit()
    flash(f"Sent {len(found)} label{'' if len(found) == 1 else 's'} to the print queue.",
          "success")
    return redirect(url_for("inventory.print_queue"))
