"""Owner and the built-in details every asset has: model, manufacturer and purchase.

A blank owner means FestOps, as it does on inv_containers. Owner is a label; it never
decides who may see or edit an asset. Purchase cost is for inventory admins only, and
callers pass `with_cost` or `show_cost` so an operator is never shown that it exists.
"""
from __future__ import annotations

import calendar
import re
from datetime import date
from decimal import Decimal

from app import db
from app.inventory.ledger import InventoryError
from app.models import Department, InvUnit
from app.models.constants import INV_OWNERSHIP_RENTED

OWNER_DEFAULT = "FestOps"
MAX_TEXT = 128
MAX_COST = 10_000_000
_MIN_YEAR, _MAX_YEAR = 1900, 2099
_DATE_HELP = "Enter a purchase date such as 2024, 3/2024 or 3/15/2024."
_DATE_FORMS = (
    re.compile(r"(?P<y>[0-9]{4})(?:-(?P<m>[0-9]{1,2})(?:-(?P<d>[0-9]{1,2}))?)?"),
    re.compile(r"(?P<m>[0-9]{1,2})/(?:(?P<d>[0-9]{1,2})/)?(?P<y>[0-9]{4})"),
)


def is_rented(unit: InvUnit) -> bool:
    return unit.ownership == INV_OWNERSHIP_RENTED


def owner_name(unit: InvUnit) -> str | None:
    """The owning department's name, FestOps when blank, or None for a rental."""
    if is_rented(unit):
        return None
    return unit.owner_department.name if unit.owner_department else OWNER_DEFAULT


def owner_choices() -> list[Department]:
    """Active departments by name. One named FestOps is left out; blank already means it."""
    rows = (db.session.query(Department).filter(Department.is_active.is_(True))
            .order_by(Department.name).all())
    return [d for d in rows if d.name != OWNER_DEFAULT]


def parse_purchase_date(raw: str | None) -> str | None:
    """Return 2024, 2024-03 or 2024-03-15, so text order is date order; None when blank."""
    text = (raw or "").strip()
    if not text:
        return None
    match = next((m for form in _DATE_FORMS if (m := form.fullmatch(text))), None)
    if match is None or not _MIN_YEAR <= int(match["y"]) <= _MAX_YEAR:
        raise InventoryError(_DATE_HELP)
    parts = [int(match[name]) for name in ("y", "m", "d") if match[name]]
    try:
        date(*(parts + [1, 1])[:3])
    except ValueError:
        raise InventoryError(_DATE_HELP) from None
    return "-".join([f"{parts[0]:04d}", *(f"{part:02d}" for part in parts[1:])])


def show_purchase_date(stored: str | None) -> str:
    """Show a stored date as 2024, Mar 2024 or Mar 15, 2024."""
    if not stored:
        return ""
    parts = stored.split("-")
    if len(parts) == 1:
        return stored
    month = calendar.month_abbr[int(parts[1])]
    return f"{month} {parts[0]}" if len(parts) == 2 else f"{month} {int(parts[2])}, {parts[0]}"


def typed_purchase_date(stored: str | None) -> str:
    """Show a stored date the way a person types it, so an unchanged form saves again."""
    year, *rest = (stored or "").split("-")
    return "/".join([*(str(int(part)) for part in rest), year])


def parse_cost(raw: str | None) -> int | None:
    """Return cents, or None when blank. Zero is a real price, as for a donation."""
    text = (raw or "").strip().removeprefix("$").replace(",", "")
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", text):
        raise InventoryError("Enter a purchase cost such as 1249.99.")
    cost = Decimal(text)
    if cost > MAX_COST:
        raise InventoryError(f"A purchase cost can be at most ${MAX_COST:,}.")
    return int(cost * 100)


def show_cost(cents: int | None) -> str:
    return "" if cents is None else f"${cents // 100:,}.{cents % 100:02d}"


def _text(label: str, raw: str | None) -> str | None:
    text = " ".join((raw or "").split())
    if len(text) > MAX_TEXT:
        raise InventoryError(f"{label} can be at most {MAX_TEXT} characters.")
    return text or None


def _owner_id(unit: InvUnit, raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    if is_rented(unit):
        raise InventoryError("A rented asset belongs to its vendor.")
    # The current owner stays allowed after its department is turned off.
    allowed = {str(d.id) for d in owner_choices()} | {str(unit.owner_department_id)}
    if text not in allowed or not text.isascii() or not text.isdigit():
        raise InventoryError("Pick an owner from the list.")
    return int(text)


def set_details(unit: InvUnit, form, *, with_cost: bool) -> None:
    """Set the details named in `form` and leave the rest alone; the caller commits.

    Every value is parsed before any is written, so one bad value changes nothing.
    """
    new = {}
    if "owner_department_id" in form:
        new["owner_department_id"] = _owner_id(unit, form.get("owner_department_id"))
    for column, label in (("model", "Model"), ("manufacturer", "Manufacturer")):
        if column in form:
            new[column] = _text(label, form.get(column))
    if "purchase_date" in form:
        new["purchase_date"] = parse_purchase_date(form.get("purchase_date"))
    if with_cost and "purchase_cost" in form:
        new["purchase_cost_cents"] = parse_cost(form.get("purchase_cost"))
    for column, value in new.items():
        setattr(unit, column, value)
    db.session.flush()
    db.session.expire(unit, ["owner_department"])
