"""FestOps label codes: C- containers, U- units, I- item types.

Codes are sequential per prefix and never reused. Labels are printed in
batches ahead of time and bound on first scan, so a printed code with no row
behind it is unused. A code above the counter was never printed; refusing it
stops a mistyped or invented code from creating a container.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from app import db
from app.inventory.codes import normalize_code
from app.inventory.ledger import InventoryError, savepoint
from app.models import (
    InvContainer, InvLabelAlias, InvLabelCode, InvLabelPrefix, InvLabelSequence,
    InvUnitIdentifier, SupplyItem,
)
from app.models.constants import (
    INV_CODE_ACTIVE, INV_CODE_ENTITY_CONTAINER, INV_CODE_ENTITY_ITEM, INV_CODE_ENTITY_UNIT,
    INV_CODE_RETIRED, INV_CODE_UNASSIGNED,
)

PREFIX_CONTAINER = "C"
PREFIX_UNIT = "U"
PREFIX_ITEM = "I"
WIDTHS = {PREFIX_CONTAINER: 4, PREFIX_UNIT: 5, PREFIX_ITEM: 4}
MAX_BATCH = 500

_CODE = re.compile(r"^([CUI])-(\d{1,9})$", re.ASCII)


def format_code(prefix: str, number: int) -> str:
    return f"{prefix}-{number:0{WIDTHS[prefix]}d}"


def parse(code: str | None) -> tuple[str, int] | None:
    match = _CODE.match(normalize_code(code))
    if not match:
        return None
    return match.group(1), int(match.group(2))


def _locked_sequence(prefix: str) -> InvLabelSequence:
    # populate_existing: a counter already in the session keeps its old next_value
    # unless the locked read overwrites it, which would hand out a repeated code.
    query = (db.session.query(InvLabelSequence).filter_by(prefix=prefix)
             .with_for_update().populate_existing())
    row = query.first()
    if row is not None:
        return row
    try:
        with savepoint():
            row = InvLabelSequence(prefix=prefix, next_value=1)
            db.session.add(row)
    except IntegrityError:
        row = query.one()
    return row


def allocate(prefix: str, count: int) -> list[str]:
    """Reserve `count` new codes. The caller commits."""
    if prefix not in WIDTHS:
        raise ValueError(f"Unknown label prefix {prefix!r}")
    if not 1 <= count <= MAX_BATCH:
        raise ValueError(f"Batch size must be 1 to {MAX_BATCH}")
    sequence = _locked_sequence(prefix)
    start = sequence.next_value
    sequence.next_value = start + count
    db.session.flush()
    return [format_code(prefix, n) for n in range(start, start + count)]


def was_issued(code: str | None) -> bool:
    parsed = parse(code)
    if parsed is None:
        return False
    prefix, number = parsed
    # populate_existing: a sequence row already in the session would otherwise
    # report a stale next_value and refuse a label another scanner just issued.
    row = (db.session.query(InvLabelSequence).filter_by(prefix=prefix)
           .populate_existing().first())
    return row is not None and 1 <= number < row.next_value


# Registry codes: one prefix letter and three Crockford Base32 symbols, such as A7K2.
# Bodies are random so a one-symbol typo rarely lands on a real code.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 4
PREFIX_ASSET = "A"
PREFIX_RENTAL = "R"
PREFIX_PLACE = "P"
PREFIX_EXPENDABLE = "E"
CONTAINER_PREFIXES = (PREFIX_CONTAINER, PREFIX_PLACE)
# The entity each letter may bind to. R and E are registered and printable only.
BINDABLE = {PREFIX_ASSET: INV_CODE_ENTITY_UNIT, PREFIX_CONTAINER: INV_CODE_ENTITY_CONTAINER,
            PREFIX_PLACE: INV_CODE_ENTITY_CONTAINER, "Q": INV_CODE_ENTITY_ITEM}
NOT_IN_USE = "{letter} labels are not in use yet."
_DRAWS = 200
# People type O for 0 and I or L for 1; Crockford leaves those letters out for this reason.
_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})
_OLD_WIDTHS = {"C": 4, "U": 5, "I": 4}


def shape(raw: str | None) -> str | None:
    """Return `raw` as a registry-shaped code, or None. Reads no table."""
    if not isinstance(raw, str):
        return None
    text = "".join(raw.split()).replace("-", "").upper().translate(_LOOKALIKES)
    if len(text) != CODE_LENGTH or any(ch not in ALPHABET for ch in text):
        return None
    return text


def label_code(raw: str | None) -> str | None:
    """Return `raw` as a label code when it has the shape and an active prefix, else None."""
    code = shape(raw)
    if code is None:
        return None
    prefix = db.session.get(InvLabelPrefix, code[0])
    return code if prefix is not None and prefix.is_active else None


def old_code(raw: str | None) -> str | None:
    """Return a pre-registry label (C-0050, U-00001, I-0101) padded as printed, or None."""
    match = _CODE.match(normalize_code(raw))
    if not match:
        return None
    letter = match.group(1)
    return f"{letter}-{int(match.group(2)):0{_OLD_WIDTHS[letter]}d}"


def lookup(code: str | None) -> InvLabelCode | None:
    return db.session.get(InvLabelCode, code) if code else None


def alias(old: str | None) -> InvLabelAlias | None:
    return db.session.get(InvLabelAlias, old) if old else None


def _taken(code: str) -> bool:
    """Report whether `code` is a registry code or would read as another scannable value."""
    if db.session.get(InvLabelCode, code) is not None:
        return True
    checks = (
        db.session.query(InvUnitIdentifier.id).filter(
            InvUnitIdentifier.normalized_value == code, InvUnitIdentifier.retired_at.is_(None)),
        db.session.query(SupplyItem.id).filter(
            (SupplyItem.barcode == code) | (SupplyItem.label_code == code)),
        db.session.query(InvContainer.id).filter(InvContainer.label_code == code),
    )
    return any(query.first() is not None for query in checks)


def _active_prefix(letter: str) -> InvLabelPrefix:
    prefix = db.session.get(InvLabelPrefix, letter) if isinstance(letter, str) else None
    if prefix is None or not prefix.is_active:
        raise InventoryError(f"{letter} is not a label letter in use.")
    return prefix


def _new_row(letter: str, **values) -> InvLabelCode:
    """Insert a row under a fresh random code. A lost race on PostgreSQL draws again."""
    for _ in range(_DRAWS):
        code = letter + "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH - 1))
        if _taken(code):
            continue
        row = InvLabelCode(code=code, prefix=letter, issued_at=datetime.utcnow(), **values)
        try:
            with savepoint():
                db.session.add(row)
                db.session.flush()
        except IntegrityError:
            continue
        return row
    raise InventoryError(f"No free {letter} codes are left. Ask an inventory admin.")


def mint(prefix: str, count: int) -> list[str]:
    """Make `count` UNASSIGNED codes for printing ahead of use. Does not commit."""
    _active_prefix(prefix)
    if type(count) is not int or not 1 <= count <= MAX_BATCH:
        raise InventoryError(f"Print 1 to {MAX_BATCH} labels at a time.")
    return [_new_row(prefix, status=INV_CODE_UNASSIGNED).code for _ in range(count)]


def _check_binding(letter: str, entity_type: str, entity_id: int) -> None:
    if letter not in BINDABLE:
        raise InventoryError(NOT_IN_USE.format(letter=letter))
    if BINDABLE[letter] != entity_type:
        raise InventoryError(f"A {letter} label cannot go on that.")
    held = (db.session.query(InvLabelCode.code)
            .filter_by(entity_type=entity_type, entity_id=entity_id, status=INV_CODE_ACTIVE)
            .first())
    if held is not None:
        raise InventoryError(f"That already has label {held.code}.")


def issue(prefix: str, entity_type: str, entity_id: int) -> str:
    """Make a code and bind it in one step, for a label printed on the spot. Does not commit."""
    _active_prefix(prefix)
    _check_binding(prefix, entity_type, entity_id)
    return _new_row(prefix, status=INV_CODE_ACTIVE, entity_type=entity_type,
                    entity_id=entity_id, assigned_at=datetime.utcnow()).code


def _locked(code: str) -> InvLabelCode | None:
    return (db.session.query(InvLabelCode).filter_by(code=code)
            .with_for_update().populate_existing().one_or_none())


def bind(code: str, entity_type: str, entity_id: int) -> None:
    """Bind a printed UNASSIGNED code on its first scan. Does not commit."""
    row = _locked(code)
    if row is None:
        raise InventoryError(f"{code} was never issued.")
    if row.status == INV_CODE_RETIRED:
        raise InventoryError(f"{code} is retired. Ask an inventory admin.")
    if row.status != INV_CODE_UNASSIGNED:
        raise InventoryError(f"{code} is already in use.")
    _check_binding(row.prefix, entity_type, entity_id)
    row.status = INV_CODE_ACTIVE
    row.entity_type, row.entity_id = entity_type, entity_id
    row.assigned_at = datetime.utcnow()
    db.session.flush()


def retire(code: str) -> None:
    """Retire an ACTIVE code for good. A code already retired is left alone. Does not commit."""
    row = _locked(code)
    if row is None or row.status == INV_CODE_UNASSIGNED:
        raise InventoryError(f"{code} is not in use, so it cannot be retired.")
    if row.status == INV_CODE_ACTIVE:
        row.status = INV_CODE_RETIRED
        row.retired_at = datetime.utcnow()
        db.session.flush()


def unretire(code: str, entity_type: str, entity_id: int) -> None:
    """Put back a code an undone retirement took. Only undo calls this. Does not commit."""
    row = _locked(code)
    if (row is None or row.status != INV_CODE_RETIRED or row.entity_type != entity_type
            or row.entity_id != entity_id):
        raise InventoryError(f"{code} cannot be given back to this.")
    row.status = INV_CODE_ACTIVE
    row.retired_at = None
    db.session.flush()
