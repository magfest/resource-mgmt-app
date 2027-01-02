"""Every write that changes where stock is or how much there is.

Each function writes an InvMovement and updates the InvStock cache or the
unit's location in the same transaction. Rows are locked before they change,
so two scanners acting on one bin get a fresh answer instead of a lost
update. Nothing here commits.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app import db
from app.inventory.codes import (
    SIGN_IN_CARD, is_card_code, normalize_code, normalize_identifier,
)
from app.inventory.audit import ACTION_CONDITION, audit_who, record_unit_change
from app.inventory.tree import would_cycle
from app.models import (
    InvContainer, InvContainerKind, InvLabelAlias, InvMovement, InvStock, InvUnit,
    InvUnitIdentifier, SupplyItem,
)
from app.models.constants import (
    INV_ACTION_ADD, INV_ACTION_ADJUST, INV_ACTION_DISCARD, INV_ACTION_MOVE,
    INV_CONDITION_FOUND, INV_CONDITION_IN_SERVICE,
    INV_CONDITION_LOST, INV_CONDITION_REPAIR, INV_CONDITION_RETIRED,
    INV_ALIAS_LABEL, INV_CODE_ACTIVE, INV_CODE_ENTITY_CONTAINER, INV_CODE_ENTITY_UNIT,
    INV_DISCARD_REASONS, INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG,
    INV_IDENT_UNIQUE_KINDS, INV_IDENT_VENDOR_TAG, INV_OWNERSHIP_OWNED, INV_OWNERSHIP_RENTED,
)

# An owned asset's number is its A code, stored as a FESTOPS_LABEL identifier.
# A MAGFest tag sits beside it as a second number; neither replaces the other.
NUMBER_KINDS = (INV_IDENT_FESTOPS_LABEL,)
# Every kind a person may scan as an asset's number; a serial must never equal one.
ASSET_NUMBER_KINDS = (INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG)

C_FOR_A_PLACE = "A C label is for a container that moves. Use a P label for a place."
P_FOR_A_MOVER = "A P label is for a place. Use a C label for a container that moves."

# Marks the ADJUST written when a move takes more than the app thinks is there.
SHORT_MOVE_NOTE = "short move"

# Codes retired within this span of a unit's newest retirement belong to it.
RETIREMENT_SPAN = timedelta(seconds=1)

INV_CONDITIONS = (INV_CONDITION_IN_SERVICE, INV_CONDITION_REPAIR,
                  INV_CONDITION_RETIRED, INV_CONDITION_LOST, INV_CONDITION_FOUND)


class InventoryError(Exception):
    """A refusal. The scanner shows the message to the operator verbatim."""


@contextmanager
def savepoint():
    """Isolate a write that may fail from the caller's transaction.

    Skipped on SQLite: pysqlite opens a SAVEPOINT in autocommit when no write
    precedes it, so the release commits and the caller's rollback cannot undo
    it. See app.services.notifications.enqueue_savepoint for the full reasoning.
    """
    if db.session.get_bind().dialect.name == "sqlite":
        yield
        return
    with db.session.begin_nested():
        yield


@dataclass(frozen=True)
class Actor:
    """Who performed a write: a signed-in user, or a named shift on a shared device."""
    user_id: str | None = None
    shift_id: int | None = None
    device_id: int | None = None


def _movement(action: str, actor: Actor, **columns) -> InvMovement:
    movement = InvMovement(
        action=action,
        performed_by_user_id=actor.user_id,
        shift_id=actor.shift_id,
        device_id=actor.device_id,
        **columns,
    )
    db.session.add(movement)
    db.session.flush()
    return movement


def _locked_stock(item_id: int, container_id: int) -> InvStock:
    """Return the stock row for update, creating it at zero if absent.

    Two scanners can create the same row at once; the loser of the unique
    constraint re-reads the winner's row.
    """
    # populate_existing: a row already in the session keeps stale values unless
    # the locked read overwrites them, which would lose another scanner's update.
    query = (db.session.query(InvStock)
             .filter_by(item_id=item_id, container_id=container_id)
             .with_for_update().populate_existing())
    row = query.first()
    if row is not None:
        return row
    try:
        with savepoint():
            row = InvStock(item_id=item_id, container_id=container_id, quantity=0)
            db.session.add(row)
    except IntegrityError:
        row = query.one()
    return row


def _require_positive(quantity: int) -> None:
    if not isinstance(quantity, int) or quantity <= 0:
        raise InventoryError("Quantity must be a whole number above zero.")


def _require_counted(item: SupplyItem) -> None:
    if item.is_serialized:
        raise InventoryError(
            f"{item.item_name} is tracked as assets; scan each asset's label instead.")


def stock_quantity(item: SupplyItem, container: InvContainer) -> int:
    row = db.session.query(InvStock).filter_by(
        item_id=item.id, container_id=container.id).first()
    return row.quantity if row else 0


def add_stock(item, container, quantity, actor) -> InvMovement:
    _require_positive(quantity)
    _require_counted(item)
    stock = _locked_stock(item.id, container.id)
    stock.quantity += quantity
    return _movement(INV_ACTION_ADD, actor, item_id=item.id, quantity=quantity,
                     to_container_id=container.id)


def move_stock(item, source, destination, quantity, actor) -> InvMovement:
    _require_positive(quantity)
    _require_counted(item)
    if source.id == destination.id:
        raise InventoryError("Source and destination are the same container.")
    # Lock in id order so two opposite moves between one pair cannot deadlock.
    rows = {c.id: _locked_stock(item.id, c.id)
            for c in sorted([source, destination], key=lambda c: c.id)}
    held = rows[source.id].quantity
    if held < quantity:
        raise InventoryError(
            f"{source.label_code} holds {held} {item.item_name}; cannot move "
            f"{quantity}. Count the container.")
    rows[source.id].quantity -= quantity
    rows[destination.id].quantity += quantity
    return _movement(INV_ACTION_MOVE, actor, item_id=item.id, quantity=quantity,
                     from_container_id=source.id, to_container_id=destination.id)


def move_stock_covering_short(item, source, destination, quantity, actor):
    """Move stock, first adding any shortfall to the source.

    Returns the MOVE row and the shortfall, which is 0 or more. A shortfall is
    written as an ADJUST credited to the actor and noted SHORT_MOVE_NOTE, so the
    source never goes negative and find_balance_mismatches() still matches.
    Every refusal in move_stock applies except a short source.
    """
    _require_positive(quantity)
    _require_counted(item)
    if source.id == destination.id:
        raise InventoryError("Source and destination are the same container.")
    rows = {c.id: _locked_stock(item.id, c.id)
            for c in sorted([source, destination], key=lambda c: c.id)}
    shortfall = max(0, quantity - rows[source.id].quantity)
    if shortfall:
        rows[source.id].quantity += shortfall
        _movement(INV_ACTION_ADJUST, actor, item_id=item.id, quantity=shortfall,
                  to_container_id=source.id, note=SHORT_MOVE_NOTE)
    rows[source.id].quantity -= quantity
    rows[destination.id].quantity += quantity
    move = _movement(INV_ACTION_MOVE, actor, item_id=item.id, quantity=quantity,
                     from_container_id=source.id, to_container_id=destination.id)
    return move, shortfall


def discard_stock(item, container, quantity, reason, actor, count_id=None) -> InvMovement:
    """Remove thrown-out stock from a container and log why.

    The reason must be one of INV_DISCARD_REASONS. A discard is an outflow, so
    the balance check treats it like a move with no destination.
    """
    if reason not in INV_DISCARD_REASONS:
        raise InventoryError("A discard needs a reason: " + ", ".join(INV_DISCARD_REASONS) + ".")
    _require_positive(quantity)
    _require_counted(item)
    stock = _locked_stock(item.id, container.id)
    if stock.quantity < quantity:
        raise InventoryError(
            f"{container.label_code} holds {stock.quantity} {item.item_name}; cannot "
            f"discard {quantity}. Count the container.")
    stock.quantity -= quantity
    return _movement(INV_ACTION_DISCARD, actor, item_id=item.id, quantity=quantity,
                     from_container_id=container.id, reason=reason, count_id=count_id)


def set_counted_quantity(item, container, counted, actor, count_id=None,
                         is_approximate=False):
    """Set a counted balance and log the difference as an ADJUST.

    Returns None when the count matches, since a zero-quantity movement is
    refused by ck_inv_movements_quantity_positive. The approximate flag follows
    the latest count, including a count that matches.
    """
    _require_counted(item)
    if not isinstance(counted, int) or counted < 0:
        raise InventoryError("A count must be a whole number, zero or more.")
    stock = _locked_stock(item.id, container.id)
    stock.is_approximate = is_approximate
    difference = counted - stock.quantity
    if difference == 0:
        return None
    stock.quantity = counted
    if difference > 0:
        return _movement(INV_ACTION_ADJUST, actor, item_id=item.id, quantity=difference,
                         to_container_id=container.id, count_id=count_id)
    return _movement(INV_ACTION_ADJUST, actor, item_id=item.id, quantity=-difference,
                     from_container_id=container.id, count_id=count_id)


def reverse_movement(movement: InvMovement, actor: Actor) -> InvMovement:
    """Write the opposite of one stock ADJUST or DISCARD, noted "undo".

    The original row stays. The reversal keeps the original's count_id so the
    count's rows remain together. A removal larger than the balance is refused.
    """
    if movement.action not in (INV_ACTION_ADJUST, INV_ACTION_DISCARD) \
            or movement.item_id is None or movement.quantity is None:
        raise InventoryError("Only a stock adjustment or discard can be reversed.")
    if movement.to_container_id is not None and movement.from_container_id is None:
        stock = _locked_stock(movement.item_id, movement.to_container_id)
        if stock.quantity < movement.quantity:
            raise InventoryError("The balance is lower than the amount to take back.")
        stock.quantity -= movement.quantity
        return _movement(INV_ACTION_ADJUST, actor, item_id=movement.item_id,
                         quantity=movement.quantity, from_container_id=movement.to_container_id,
                         count_id=movement.count_id, note="undo")
    if movement.from_container_id is not None and movement.to_container_id is None:
        stock = _locked_stock(movement.item_id, movement.from_container_id)
        stock.quantity += movement.quantity
        return _movement(INV_ACTION_ADJUST, actor, item_id=movement.item_id,
                         quantity=movement.quantity, to_container_id=movement.from_container_id,
                         count_id=movement.count_id, note="undo")
    raise InventoryError("Only a one-sided stock movement can be reversed.")


def _already_taken(normalized: str) -> InventoryError:
    return InventoryError(f"{normalized} is already on another asset.")


def _is_taken(unit: InvUnit, kind: str, normalized: str) -> bool:
    """Report whether an active identifier already claims this code."""
    query = (db.session.query(InvUnitIdentifier.id)
             .filter(InvUnitIdentifier.kind == kind,
                     InvUnitIdentifier.normalized_value == normalized,
                     InvUnitIdentifier.retired_at.is_(None)))
    if kind == INV_IDENT_VENDOR_TAG:
        # A vendor tag is only unique within one vendor's numbering.
        query = (query.join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id)
                 .filter(InvUnit.vendor_name == unit.vendor_name))
    return query.first() is not None


def _active_numbers(unit: InvUnit, kinds=NUMBER_KINDS) -> list[InvUnitIdentifier]:
    # Queried, not read from unit.identifiers, which may be loaded and stale.
    return (db.session.query(InvUnitIdentifier)
            .filter(InvUnitIdentifier.unit_id == unit.id,
                    InvUnitIdentifier.kind.in_(kinds),
                    InvUnitIdentifier.retired_at.is_(None))
            .order_by(InvUnitIdentifier.id).all())


def add_identifier(unit: InvUnit, kind: str, value: str) -> InvUnitIdentifier:
    """Attach an identifier. An owned unit keeps one A code; a tag may sit beside it.

    Rented units are exempt from the one-code rule.
    """
    # Every write of an identifier passes here; a card value stored on a unit
    # would make the resolver and the sign-in screen disagree about a scan.
    if is_card_code(value):
        raise InventoryError(SIGN_IN_CARD)
    if kind in NUMBER_KINDS and unit.ownership == INV_OWNERSHIP_OWNED:
        if _active_numbers(unit):
            raise InventoryError(
                "This asset already has a number. Replace it on the Assets page.")
    try:
        normalized = normalize_identifier(kind, value or "")
    except ValueError as error:
        raise InventoryError(str(error)) from error
    if not normalized:
        raise InventoryError("That number is blank.")
    if (kind in INV_IDENT_UNIQUE_KINDS or kind == INV_IDENT_VENDOR_TAG) \
            and _is_taken(unit, kind, normalized):
        raise _already_taken(normalized)
    identifier = InvUnitIdentifier(unit_id=unit.id, kind=kind, value=value.strip(),
                                   normalized_value=normalized)
    # The check above can lose a race; the partial unique index decides, and the
    # savepoint keeps the caller's transaction usable after the loss on PostgreSQL;
    # on SQLite the caller rolls back.
    try:
        with savepoint():
            db.session.add(identifier)
            db.session.flush()
    except IntegrityError as error:
        raise _already_taken(normalized) from error
    # The identifiers collection may already be loaded and would miss this row.
    db.session.expire(unit, ["identifiers"])
    return identifier


def _registry_row(identifier: InvUnitIdentifier):
    """The registry row behind an A code identifier, or None for any other identifier."""
    from app.inventory import labels  # labels imports this module
    if identifier.kind != INV_IDENT_FESTOPS_LABEL:
        return None
    row = labels.lookup(identifier.normalized_value)
    # Codes recorded before the registry, and test fixtures, have no row.
    if row is None or row.entity_type != INV_CODE_ENTITY_UNIT \
            or row.entity_id != identifier.unit_id:
        return None
    return row


def retire_identifier(identifier: InvUnitIdentifier) -> None:
    """Free an identifier's code for reuse; an A code is also retired in the registry.

    The row stays as history.
    """
    from app.inventory import labels
    if identifier.retired_at is None:
        identifier.retired_at = datetime.utcnow()
        row = _registry_row(identifier)
        if row is not None:
            labels.retire(row.code)
        db.session.flush()


def restore_identifier(identifier: InvUnitIdentifier) -> None:
    """Put back an identifier an undone retirement took, its registry code included."""
    from app.inventory import labels
    identifier.retired_at = None
    row = _registry_row(identifier)
    if row is not None:
        labels.unretire(row.code, INV_CODE_ENTITY_UNIT, identifier.unit_id)


def replace_number(unit: InvUnit, kind: str, value: str, actor: Actor) -> InvUnitIdentifier:
    """Give a unit a new number of `kind` and retire its old one of that kind.

    Replacing a number with itself returns the existing row. A code held by
    another active unit is refused before anything is retired. A new A code
    must be a printed label that no asset holds yet; it is bound to this unit.
    """
    from app.inventory import labels
    if kind not in ASSET_NUMBER_KINDS:
        raise InventoryError(f"{kind} is not an asset number.")
    # Refused before any retirement; on SQLite the savepoint below does not undo one.
    if is_card_code(value):
        raise InventoryError(SIGN_IN_CARD)
    try:
        normalized = normalize_identifier(kind, value or "")
    except ValueError as error:
        raise InventoryError(str(error)) from error
    code = None
    if kind == INV_IDENT_FESTOPS_LABEL:
        if unit.ownership == INV_OWNERSHIP_RENTED:
            raise InventoryError("A rented asset keeps its R code.")
        code = labels.label_code(value)
        if code is None or code[0] != labels.PREFIX_ASSET:
            raise InventoryError(
                "Type a printed A label, or use Give this asset an A number.")
        normalized = code
        # Read before any retirement; on SQLite the savepoint below does not undo one.
        refusal = labels.bind_refusal(code)
        if refusal:
            raise InventoryError(refusal)
    current = _active_numbers(unit, (kind,))
    for identifier in current:
        if identifier.normalized_value == normalized:
            return identifier
    if normalized and _is_taken(unit, kind, normalized):
        raise _already_taken(normalized)
    # The savepoint undoes the retirements if a lost race fails the add on PostgreSQL;
    # on SQLite the caller rolls back.
    with savepoint():
        for identifier in current:
            retire_identifier(identifier)
        # After the old code retires: a unit holds one ACTIVE registry row.
        if code is not None:
            labels.bind(code, INV_CODE_ENTITY_UNIT, unit.id)
        return add_identifier(unit, kind, code or value)


def _retirement_codes(unit: InvUnit) -> list[InvUnitIdentifier]:
    """The codes the unit's retirement took, or none when it already holds a live code.

    Retirement stamps every code in one loop, microseconds apart. A number replaced
    earlier was retired by a separate post, so it falls outside RETIREMENT_SPAN.
    Undo of a retiring check restores its own codes first, so this returns none.
    """
    rows = (db.session.query(InvUnitIdentifier)
            .filter(InvUnitIdentifier.unit_id == unit.id).all())
    if not rows or any(row.retired_at is None for row in rows):
        return []
    newest = max(row.retired_at for row in rows)
    return [row for row in rows if newest - row.retired_at <= RETIREMENT_SPAN]


def set_condition(unit: InvUnit, condition: str) -> None:
    """Set a unit's lasting condition; retiring a unit retires its identifiers.

    Leaving RETIRED gives back the codes the retirement took, except the A code:
    a retired code stays retired, and the asset is given a new one. It refuses,
    changing nothing, when another asset has since taken one of them.
    """
    if condition not in INV_CONDITIONS:
        raise InventoryError(f"{condition} is not a condition.")
    if (unit.condition == INV_CONDITION_RETIRED and condition != INV_CONDITION_RETIRED
            and unit.name_key is not None):
        # A retired unit gave its name back; the live-name unique index refuses a second holder.
        holder = (db.session.query(InvUnit)
                  .filter(InvUnit.name_key == unit.name_key, InvUnit.id != unit.id,
                          InvUnit.condition != INV_CONDITION_RETIRED).first())
        if holder is not None:
            raise InventoryError(
                f"{holder.name} is already the name of another asset. Rename one first.")
    restored = []
    if unit.condition == INV_CONDITION_RETIRED and condition != INV_CONDITION_RETIRED:
        restored = [identifier for identifier in _retirement_codes(unit)
                    if identifier.kind != INV_IDENT_FESTOPS_LABEL]
        for identifier in restored:
            unique = (identifier.kind in INV_IDENT_UNIQUE_KINDS
                      or identifier.kind == INV_IDENT_VENDOR_TAG)
            if unique and _is_taken(unit, identifier.kind, identifier.normalized_value):
                raise InventoryError(
                    f"{identifier.normalized_value} is now on another asset. "
                    "Remove it there first.")
    for identifier in restored:
        identifier.retired_at = None
    unit.condition = condition
    if condition == INV_CONDITION_RETIRED:
        for identifier in unit.identifiers:
            retire_identifier(identifier)
    db.session.flush()


def retire_received_unit(unit: InvUnit, actor: Actor) -> None:
    """Undo a receipt: retire the unit and every identifier so it stops resolving."""
    set_condition(unit, INV_CONDITION_RETIRED)


def add_unit(item, container, actor, identifiers: list[tuple[str, str]],
             name: str | None = None, rental_line=None) -> InvUnit:
    """Create a unit from (kind, value) identifiers, a name, or both.

    A rental line makes the unit rented; its vendor is set before the identifiers,
    because a vendor tag is checked against that vendor's other tags.
    A unit with no identifiers needs a name. The container may be None for
    gear that has not been shelved yet. A refusal raises InventoryError; the
    caller rolls back the partial unit.
    """
    # names and unit_fields import InventoryError from this module.
    from app.inventory.names import set_unit_name
    from app.inventory.unit_fields import apply_model_defaults
    if not item.is_serialized:
        raise InventoryError(
            f"{item.item_name} is counted stock; scan the item and enter a quantity.")
    if not identifiers and not (name or "").strip():
        raise InventoryError("An asset needs a name or at least one number.")
    container_id = container.id if container else None
    with savepoint():
        unit = InvUnit(item_id=item.id, current_container_id=container_id,
                       created_by_user_id=actor.user_id)
        if rental_line is not None:
            unit.ownership = INV_OWNERSHIP_RENTED
            unit.rental_line_id = rental_line.id
            unit.vendor_name = rental_line.order.vendor_name
            unit.rental_reference = rental_line.order.reference
        db.session.add(unit)
        db.session.flush()
        set_unit_name(unit, name)
        for kind, value in identifiers:
            add_identifier(unit, kind, value)
        apply_model_defaults(unit)
        _movement(INV_ACTION_ADD, actor, item_id=item.id, unit_id=unit.id,
                  to_container_id=container_id)
    return unit


def mark_found(unit, actor) -> bool:
    """Turn a Lost unit into Found and record it; return whether anything changed."""
    if unit.condition != INV_CONDITION_LOST:
        return False
    set_condition(unit, INV_CONDITION_FOUND)
    # Same record the asset page writes for a condition change, so History reads it.
    record_unit_change(unit.id, ACTION_CONDITION,
                       {"condition": {"old": INV_CONDITION_LOST, "new": INV_CONDITION_FOUND}},
                       audit_who(actor))
    return True


def move_unit(unit, destination, actor, action=INV_ACTION_MOVE, count_id=None) -> InvMovement:
    """Move one unit. The Move and Unit stations and the check put-away call it.

    A Lost unit becomes Found. No caller passes action or count_id today.
    """
    (db.session.query(InvUnit).filter_by(id=unit.id)
     .with_for_update().populate_existing().one())
    if unit.current_container_id == destination.id:
        raise InventoryError(f"That asset is already in {destination.label_code}.")
    source_id = unit.current_container_id
    unit.current_container_id = destination.id
    movement = _movement(action, actor, item_id=unit.item_id, unit_id=unit.id,
                         from_container_id=source_id, to_container_id=destination.id,
                         count_id=count_id)
    mark_found(unit, actor)
    return movement


def _container_exists(code: str) -> bool:
    return db.session.query(InvContainer.id).filter_by(label_code=code).first() is not None


def _lock_container(container: InvContainer) -> InvContainer:
    """Lock the container row and refresh it from the database."""
    return (db.session.query(InvContainer).filter_by(id=container.id)
            .with_for_update().populate_existing().one())


def _letter_refusal(code: str, kind: InvContainerKind) -> str | None:
    """Why `kind` cannot carry a label with this letter, or None when it can."""
    from app.inventory import labels  # labels imports this module
    if code[:1] == labels.PREFIX_CONTAINER and kind.is_fixed:
        return C_FOR_A_PLACE
    if code[:1] == labels.PREFIX_PLACE and not kind.is_fixed:
        return P_FOR_A_MOVER
    return None


def create_container(label_code, kind: InvContainerKind, actor, parent=None,
                     name=None) -> InvContainer:
    """Create a container on a printed label and bind the label to it.

    A C label goes on something that moves and a P label on a place; the kind's
    is_fixed decides which. The registry refuses a label never printed or already used.
    """
    from app.inventory import labels
    code = normalize_code(label_code)
    refusal = _letter_refusal(code, kind)
    if refusal:
        raise InventoryError(refusal)
    if _container_exists(code):
        raise InventoryError(f"{code} is already a container.")
    container = InvContainer(label_code=code, kind_id=kind.id,
                             parent_id=parent.id if parent else None,
                             name=(name or "").strip() or None,
                             created_by_user_id=actor.user_id)
    # The check above can lose a race; the unique label decides. The savepoint
    # keeps the caller's transaction usable on PostgreSQL; on SQLite the caller
    # rolls back.
    try:
        with savepoint():
            db.session.add(container)
            db.session.flush()
    except IntegrityError as error:
        raise InventoryError(f"{code} is already a container.") from error
    labels.bind(code, INV_CODE_ENTITY_CONTAINER, container.id)
    _movement(INV_ACTION_ADD, actor, subject_container_id=container.id,
              to_container_id=parent.id if parent else None)
    return container


def recode_container(container: InvContainer, new_kind: InvContainerKind, actor) -> str:
    """Move a container between a movable and a fixed kind under a new label; return the code.

    The old code is retired and kept as an alias, so the relabel list shows the
    label to replace and the old label still scans until it is replaced.
    """
    from app.inventory import labels
    old = container.label_code
    row = labels.lookup(old)
    # Containers labelled before the registry, and test fixtures, have no row.
    if row is not None and row.status == INV_CODE_ACTIVE \
            and row.entity_type == INV_CODE_ENTITY_CONTAINER and row.entity_id == container.id:
        labels.retire(old)
    prefix = labels.PREFIX_PLACE if new_kind.is_fixed else labels.PREFIX_CONTAINER
    new = labels.issue(prefix, INV_CODE_ENTITY_CONTAINER, container.id)
    container.label_code = new
    container.kind_id = new_kind.id
    # An older label for this container now leads to the new code.
    (db.session.query(InvLabelAlias)
     .filter_by(entity_type=INV_CODE_ENTITY_CONTAINER, entity_id=container.id)
     .update({InvLabelAlias.new_code: new}, synchronize_session="fetch"))
    db.session.add(InvLabelAlias(old_code=old, old_kind=INV_ALIAS_LABEL,
                                 entity_type=INV_CODE_ENTITY_CONTAINER,
                                 entity_id=container.id, new_code=new))
    db.session.flush()
    return new


def move_container(container, new_parent, actor) -> InvMovement:
    # Lock first: the cycle check reads the parent chain, which a concurrent
    # move of this container or an ancestor can change.
    _lock_container(container)
    if would_cycle(container, new_parent):
        raise InventoryError(
            f"{new_parent.label_code} is inside {container.label_code}; a container "
            f"cannot go inside itself.")
    old_parent_id = container.parent_id
    container.parent_id = new_parent.id if new_parent else None
    return _movement(INV_ACTION_MOVE, actor, subject_container_id=container.id,
                     from_container_id=old_parent_id,
                     to_container_id=new_parent.id if new_parent else None)
