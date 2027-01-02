"""Scan resolver: turn one scanned value into a container, unit, item, or a question.

Ranks, first match wins: sign-in card, old label (through its alias), label code,
MAGFest tag, vendor tag, serial or MAC, then maker barcode. A value that matches
more than one unit at its rank is ambiguous; the resolver never picks one.
"""
from __future__ import annotations

from dataclasses import dataclass

from app import db
from app.inventory import labels
from app.inventory.codes import barcode_forms, normalize_code, normalize_mac
from app.inventory.sign_in import is_card_code
from app.models import InvContainer, InvUnit, InvUnitIdentifier, SupplyItem
from app.models.constants import (
    INV_ALIAS_LABEL, INV_CODE_ENTITY_CONTAINER, INV_CODE_ENTITY_ITEM, INV_CODE_ENTITY_UNIT,
    INV_CODE_RETIRED, INV_CODE_UNASSIGNED, INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAC,
    INV_IDENT_MAGFEST_TAG, INV_IDENT_SERIAL, INV_IDENT_VENDOR_TAG,
)

NO_LONGER_USED = "This label is no longer used. Ask an inventory admin."

KIND_CONTAINER = "CONTAINER"
KIND_UNIT = "UNIT"
KIND_ITEM = "ITEM"
KIND_UNUSED = "UNUSED"
KIND_AMBIGUOUS = "AMBIGUOUS"
KIND_UNKNOWN = "UNKNOWN"
KIND_CARD = "CARD"


@dataclass(frozen=True)
class Resolution:
    """What a scan means. `candidates` holds every match when kind is AMBIGUOUS.

    Candidates are units, or items when several share a barcode. Inactive containers
    and items still resolve, so a station checks `is_active` before acting on one.

    `prefix` is the letter of any label code, and of an UNUSED one waiting to be bound.
    `old_code` is set when an old label found its thing; `code` is then the new code.
    `refusal` is text a station shows in place of its own unknown-code message.
    """
    kind: str
    code: str
    container: InvContainer | None = None
    unit: InvUnit | None = None
    item: SupplyItem | None = None
    prefix: str | None = None
    candidates: tuple = ()
    old_code: str | None = None
    refusal: str | None = None


def _units_with(kinds: list[str], values: set[str]) -> list[InvUnit]:
    """Units holding an active identifier of these kinds, once each."""
    rows = (db.session.query(InvUnit)
            .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id)
            .filter(InvUnitIdentifier.kind.in_(kinds),
                    InvUnitIdentifier.normalized_value.in_(values),
                    InvUnitIdentifier.retired_at.is_(None))
            .order_by(InvUnit.id).all())
    return list(dict.fromkeys(rows))


def _from_units(code: str, units: list[InvUnit]) -> Resolution | None:
    if not units:
        return None
    if len(units) == 1:
        return Resolution(KIND_UNIT, code, unit=units[0])
    return Resolution(KIND_AMBIGUOUS, code, candidates=tuple(units))


def _from_items(code: str, items: list[SupplyItem]) -> Resolution | None:
    if not items:
        return None
    if len(items) == 1:
        return Resolution(KIND_ITEM, code, item=items[0])
    return Resolution(KIND_AMBIGUOUS, code, candidates=tuple(items))


def _item_barcode(code: str) -> list[SupplyItem]:
    """Return the items whose maker barcode matches, trying the scan's check-digit forms in turn."""
    for form in barcode_forms(code):
        items = (db.session.query(SupplyItem).filter_by(barcode=form)
                 .order_by(SupplyItem.id).all())
        if items:
            return items
    return []


def _entity(code: str) -> Resolution | None:
    """Find the thing holding a label code by its own field."""
    prefix = code[0]
    if prefix in labels.CONTAINER_PREFIXES:
        container = db.session.query(InvContainer).filter_by(label_code=code).first()
        if container is not None:
            return Resolution(KIND_CONTAINER, code, container=container, prefix=prefix)
    elif prefix in (labels.PREFIX_ASSET, labels.PREFIX_RENTAL):
        found = _from_units(code, _units_with([INV_IDENT_FESTOPS_LABEL], {code}))
        if found:
            return found
    elif prefix == labels.PREFIX_ITEM:
        items = (db.session.query(SupplyItem).filter_by(label_code=code)
                 .order_by(SupplyItem.id).all())
        found = _from_items(code, items)
        if found:
            return found
    return None


def _resolve_label(code: str) -> Resolution | None:
    """Resolve a label code, or None to let the identifier ranks try it."""
    found = _entity(code)
    if found is not None:
        return found
    row = labels.lookup(code)
    if row is None:
        return None
    if row.status == INV_CODE_UNASSIGNED:
        # A printed label waiting for its first scan.
        if row.prefix in labels.BIND_ON_SCAN:
            return Resolution(KIND_UNUSED, code, prefix=row.prefix)
        return Resolution(KIND_UNKNOWN, code, prefix=row.prefix,
                          refusal=labels.NOT_IN_USE.format(letter=row.prefix))
    if row.status == INV_CODE_RETIRED:
        # A container moved between movable and fixed kinds keeps its old code as an alias.
        found = _resolve_alias(code)
        if found is not None:
            return found
        return Resolution(KIND_UNKNOWN, code, prefix=row.prefix,
                          refusal=f"{code} is retired. Ask an inventory admin.")
    return None


_ALIAS_MODELS = {INV_CODE_ENTITY_CONTAINER: (InvContainer, KIND_CONTAINER, "container"),
                 INV_CODE_ENTITY_UNIT: (InvUnit, KIND_UNIT, "unit"),
                 INV_CODE_ENTITY_ITEM: (SupplyItem, KIND_ITEM, "item")}


def _resolve_alias(old: str) -> Resolution | None:
    """Resolve an old label through the code that replaced it."""
    row = labels.alias(old)
    # TAG rows record a tag-only asset; the tag itself scans through the identifier ranks.
    if row is None or row.old_kind != INV_ALIAS_LABEL:
        return None
    model, kind, field = _ALIAS_MODELS[row.entity_type]
    entity = db.session.get(model, row.entity_id)
    if entity is None:
        return None
    return Resolution(kind, row.new_code, prefix=row.new_code[0], old_code=old,
                      **{field: entity})


def resolve(raw: str | None) -> Resolution:
    """Resolve a scanned or typed value. Never creates or changes a row."""
    code = normalize_code(raw)
    if not code:
        return Resolution(KIND_UNKNOWN, code)
    # The scan shell sends a scanned card to sign-in. A card typed into a field
    # that is resolved lands here; tag and serial writes refuse cards themselves.
    if is_card_code(code):
        return Resolution(KIND_CARD, code)
    old = labels.old_code(code)
    if old is not None:
        found = _resolve_alias(old)
        if found is not None:
            return found
    new = labels.label_code(code)
    if new is not None:
        found = _resolve_label(new)
        if found is not None:
            return found
    # Vendor text can look like a label, so a code nothing holds still tries the identifier ranks.
    serial_values = {code}
    mac = normalize_mac(code)
    if mac:
        serial_values.add(mac)
    ranks = (
        ([INV_IDENT_MAGFEST_TAG], {code}),
        ([INV_IDENT_VENDOR_TAG], {code}),
        ([INV_IDENT_SERIAL, INV_IDENT_MAC], serial_values),
    )
    for kinds, values in ranks:
        found = _from_units(code, _units_with(kinds, values))
        if found:
            return found
    found = _from_items(code, _item_barcode(code))
    if found:
        return found
    return Resolution(KIND_UNKNOWN, code, refusal=NO_LONGER_USED if old else None)
