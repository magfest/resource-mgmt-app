"""Check station rules: one pass over an asset on a CT60 scanner.

Find the unit, give it a number if it has none, check it, place it in the
scanner's home container and queue its info label. Nothing here commits; the
caller does, so a refusal rolls the whole pass back.
"""
from __future__ import annotations

import re

from sqlalchemy.orm import selectinload

from app import db
from app.inventory.checks import finish_check, open_check_for, put_away, unit_code
from app.inventory.labels import PREFIX_ASSET, PREFIX_RENTAL, issue
from app.inventory.ledger import (
    NUMBER_KINDS, Actor, InventoryError, add_identifier, move_unit, savepoint,
)
from app.inventory.printing import fields_for_unit, last_job_for, unit_number
from app.inventory.receive import label_job
from app.inventory.tree import ancestors
from app.inventory.unit_fields import spec_line
from app.models import (
    InvCheck, InvContainer, InvGearKind, InvUnit, InvUnitIdentifier, InvUnitValue, SupplyItem,
)
from app.models.constants import (
    INV_CHECK_FAILED, INV_CHECK_PASSED, INV_CODE_ENTITY_UNIT, INV_CONDITION_RETIRED,
    INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG,
    INV_JOB_FAILED, INV_OWNERSHIP_OWNED,
)

NOT_THE_LAST = "Scan the asset again, then where it's going."
RETIRED_NOT_PLACED = "A retired asset is not placed."


def digit_candidates(digits: str, limit: int = 10) -> list[InvUnit]:
    """Live units with no A code whose name ends in the typed number.

    Matches the last digit run of the name as an integer, so "3" finds TV-X-003
    and not TV-X-013. A unit with an A code is found by scanning that label.
    """
    digits = (digits or "").strip()
    if not digits.isascii() or not digits.isdigit():
        return []
    stripped = digits.lstrip("0")
    if not stripped:
        return []
    numbered = (db.session.query(InvUnitIdentifier.id)
                .filter(InvUnitIdentifier.unit_id == InvUnit.id,
                        InvUnitIdentifier.kind.in_(NUMBER_KINDS),
                        InvUnitIdentifier.retired_at.is_(None)).exists())
    # LIKE only narrows the rows; the integer comparison below decides.
    rows = (db.session.query(InvUnit)
            .options(selectinload(InvUnit.item).selectinload(SupplyItem.gear_kind)
                     .selectinload(InvGearKind.fields),
                     selectinload(InvUnit.values).selectinload(InvUnitValue.field),
                     selectinload(InvUnit.values).selectinload(InvUnitValue.choice))
            .filter(InvUnit.name_key.like(f"%{stripped}%"),
                    InvUnit.condition != INV_CONDITION_RETIRED, ~numbered)
            .order_by(InvUnit.name_key, InvUnit.id).all())
    wanted = int(stripped)
    found = []
    for unit in rows:
        runs = re.findall(r"\d+", unit.name or "")
        if runs and int(runs[-1]) == wanted:
            found.append(unit)
            if len(found) == limit:
                break
    return found


def number_refusal(unit: InvUnit) -> str | None:
    """Why this unit cannot get a new A code, or None when it can.

    A MAGFest tag does not count: the A code sits beside it.
    """
    if unit.condition == INV_CONDITION_RETIRED:
        return "A retired asset cannot be given a number."
    if unit.ownership != INV_OWNERSHIP_OWNED and unit.rental_line_id is None:
        return "A rented asset gets no number yet."
    # Queried, not read from unit.identifiers, which may be loaded and stale.
    if (db.session.query(InvUnitIdentifier.id)
            .filter(InvUnitIdentifier.unit_id == unit.id,
                    InvUnitIdentifier.kind.in_(NUMBER_KINDS),
                    InvUnitIdentifier.retired_at.is_(None)).first()):
        return "This asset already has a number."
    return None


def tag_required(unit: InvUnit) -> bool:
    """True when the unit's type needs a MAGFest tag and the unit holds none."""
    if not unit.item.needs_asset_tag:
        return False
    return (db.session.query(InvUnitIdentifier.id)
            .filter(InvUnitIdentifier.unit_id == unit.id,
                    InvUnitIdentifier.kind == INV_IDENT_MAGFEST_TAG,
                    InvUnitIdentifier.retired_at.is_(None)).first()) is None


def give_unit_number(unit: InvUnit) -> str:
    """Issue a new code for a unit with none, store it as its number, and return it.

    An asset on a rental line gets an R code for that rental's event; others get an A code.

    A second click reaches add_identifier or the registry's one-ACTIVE-row index and
    is refused there; replace_number would swap the number instead.
    """
    refusal = number_refusal(unit)
    if refusal:
        raise InventoryError(refusal)
    line = unit.rental_line
    with savepoint():
        code = (issue(PREFIX_RENTAL, INV_CODE_ENTITY_UNIT, unit.id, line.order.event_cycle_id)
                if line is not None else issue(PREFIX_ASSET, INV_CODE_ENTITY_UNIT, unit.id))
        add_identifier(unit, INV_IDENT_FESTOPS_LABEL, code)
    return code


def needs_info_label(unit: InvUnit) -> bool:
    """True when an owned unit has a number and no current, usable info label job.

    A rented asset's label prints only when someone asks for it.
    """
    if unit.ownership != INV_OWNERSHIP_OWNED:
        return False
    number = unit_number(unit)
    if number is None:
        return False
    job = last_job_for(unit=unit)
    return (job is None or job.status == INV_JOB_FAILED or job.code != number
            or job.fields != fields_for_unit(unit))


def finish_unit(check: InvCheck, answers: dict, actor: Actor, home: InvContainer | None,
                failed_condition: str | None = None, note: str | None = None,
                line_ids: list | None = None, client_request_id: str | None = None) -> dict:
    """Finish the check, then place the unit at `home` and queue its info label.

    A label failure, such as no print route, does not undo the check; its text comes
    back in `label`. A retired unit is neither placed nor labelled.
    """
    unit = check.unit
    # Retiring retires the numbers, so the code is read first.
    code = unit_code(unit)
    check = finish_check(check, answers, actor, failed_condition, note, line_ids)
    placed = None
    label = "none"
    if unit.condition != INV_CONDITION_RETIRED:
        if home is not None:
            # A unit already somewhere inside home, such as on a pallet, keeps that spot.
            if not _inside(unit.current_container, home):
                move_unit(unit, home, actor)
            placed = home.name
        if needs_info_label(unit):
            try:
                with savepoint():
                    label_job(unit, actor, client_request_id)
                label = "queued"
            except InventoryError as error:
                label = str(error)
    return {"status": check.status, "condition": unit.condition, "code": code,
            "name": unit.name or code, "placed": placed, "label": label}


def _inside(container: InvContainer | None, home: InvContainer) -> bool:
    if container is None:
        return False
    return container.id == home.id or any(c.id == home.id for c in ancestors(container))


def place_last(actor: Actor, container_code: str, unit_id: int) -> str:
    """Put the unit this scanner finished last into a scanned container; return its name."""
    query = db.session.query(InvCheck).filter(
        InvCheck.status.in_((INV_CHECK_PASSED, INV_CHECK_FAILED)))
    if actor.shift_id is not None:
        query = query.filter(InvCheck.device_id == actor.device_id,
                             InvCheck.shift_id == actor.shift_id)
    else:
        query = query.filter(InvCheck.performed_by_user_id == actor.user_id,
                             InvCheck.shift_id.is_(None))
    newest = query.order_by(InvCheck.id.desc()).first()
    # A started check means the volunteer has moved on; the pallet is for the next unit.
    open_one = open_check_for(actor)
    if newest is None or newest.unit_id != unit_id or (
            open_one is not None and open_one.unit_id != unit_id):
        raise InventoryError(NOT_THE_LAST)
    unit = newest.unit
    if unit.condition == INV_CONDITION_RETIRED:
        raise InventoryError(RETIRED_NOT_PLACED)
    refusal = put_away(unit, container_code, actor)
    if refusal:
        raise InventoryError(refusal)
    return unit.current_container.name


def unit_card(unit: InvUnit) -> dict:
    """The facts the station shows for a unit."""
    code = unit_code(unit)
    return {"unit_id": unit.id, "name": unit.name or code, "type": unit.item.item_name,
            "spec": spec_line(unit), "code": code,
            "asset_tag_required": tag_required(unit)}
