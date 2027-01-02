"""Assets list: search, filter, download, and set one owner for everything found."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from flask import flash, redirect, request, url_for
from sqlalchemy import false, func, or_
from sqlalchemy.orm import selectinload

from app import db
from app.inventory.asset_details import OWNER_DEFAULT, is_rented, owner_choices, owner_name
from app.inventory.audit import ACTION_FIELDS, record_unit_change
from app.inventory.checks import unit_code
from app.inventory.codes import normalize_code, normalize_identifier, normalize_mac
from app.inventory.csv_export import csv_response
from app.inventory.history import CONDITION_WORDS, COST_KEY
from app.inventory.last_check import (
    CHECK_WORDS, check_filter, check_word, counted_units, default_since, last_seen_dates,
    latest_check_rows, parse_since, since_start,
)
from app.inventory.names import name_key
from app.inventory.printing import local_day, local_iso, local_today
from app.inventory.resolver import KIND_AMBIGUOUS, KIND_UNIT, resolve
from app.inventory.tree import contained_ids, display_name, path_text, place_name, top_of
from app.inventory.unit_fields import active_fields, unit_model
from app.models import (
    Department, InvContainer, InvField, InvFlag, InvGearKind, InvRentalLine, InvUnit,
    InvUnitIdentifier, InvUnitValue, SupplyItem,
)
from app.models.constants import (
    INV_CONDITION_RETIRED, INV_FIELD_BOOL, INV_FIELD_CHOICE, INV_IDENT_MAC,
    INV_OWNERSHIP_RENTED,
)
from app.routes import get_user_ctx
from . import inventory_bp
from .admin_units import CONDITION_PILLS
from .helpers import (
    admin_actor, is_inventory_admin, page_of, render_inventory_page, require_inventory_admin,
    require_inventory_operator,
)

PAGE_SIZE = 50
NAMES_SHOWN = 20
FESTOPS, RENTED, NOT_PLACED = "festops", "rented", "none"
STATUS_WORDS = {
    "in_service": "In service", "broken": "Broken", "repair": "In repair", "lost": "Lost",
    "found": "Found", "checked": "Checked", "not_checked": "Not checked",
    "no_number": "No number yet", "retired": "Retired",
}
# The two that count checks from the `since` date.
DATED = ("checked", "not_checked")

# The units table reads these on every row.
_ROW_LOADS = (selectinload(InvUnit.item),
              selectinload(InvUnit.current_container).selectinload(InvContainer.kind),
              selectinload(InvUnit.identifiers), selectinload(InvUnit.owner_department),
              selectinload(InvUnit.rental_line))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_condition(q: str):
    """Units matched by the resolver, name, model, manufacturer or a number.

    Retiring an asset retires its numbers too, so a retired asset is matched by those.
    """
    clauses = []
    resolution = resolve(q)
    if resolution.kind == KIND_UNIT:
        clauses.append(InvUnit.id == resolution.unit.id)
    elif resolution.kind == KIND_AMBIGUOUS:
        ids = [c.id for c in resolution.candidates if isinstance(c, InvUnit)]
        if ids:
            clauses.append(InvUnit.id.in_(ids))
    key = name_key(q)
    if key is not None:
        clauses.append(InvUnit.name_key.like(f"%{_like_escape(key)}%", escape="\\"))
        words = f"%{_like_escape(key)}%"
        clauses += [func.lower(column).like(words, escape="\\")
                    for column in (InvUnit.model, InvUnit.manufacturer)]
        clauses.append(InvUnit.rental_line_id.in_(
            db.session.query(InvRentalLine.id)
            .filter(func.lower(InvRentalLine.model).like(words, escape="\\"))))
    patterns = {normalize_code(q)}
    if normalize_mac(q):
        patterns.add(normalize_identifier(INV_IDENT_MAC, q))
    patterns.discard("")
    for pattern in patterns:
        clauses.append(db.session.query(InvUnitIdentifier.id).filter(
            InvUnitIdentifier.unit_id == InvUnit.id,
            or_(InvUnitIdentifier.retired_at.is_(None),
                InvUnit.condition == INV_CONDITION_RETIRED),
            InvUnitIdentifier.normalized_value.like(
                f"%{_like_escape(pattern)}%", escape="\\")).exists())
    return or_(*clauses) if clauses else false()


def _filter_fields(kind: InvGearKind | None) -> list[InvField]:
    """Active CHOICE and BOOL fields of the kind; the only ones the page can filter on."""
    return [f for f in active_fields(kind)
            if f.field_type in (INV_FIELD_CHOICE, INV_FIELD_BOOL)]


def _number(raw: str) -> int | None:
    """An id from the address, or None. Python's int() also takes digits such as Arabic ones."""
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else None


def _field_answer(field: InvField, raw: str) -> tuple[str, str] | None:
    """The valid answer and its word, or None."""
    if field.field_type == INV_FIELD_BOOL:
        return (raw, raw.capitalize()) if raw in ("yes", "no") else None
    label = {c.id: c.label for c in field.choices}.get(_number(raw))
    return (raw, label) if label else None


def _value_matches(field: InvField, answer: str):
    if field.field_type == INV_FIELD_BOOL:
        column_test = InvUnitValue.bool_value.is_(answer == "yes")
    else:
        column_test = InvUnitValue.choice_id == int(answer)
    return (db.session.query(InvUnitValue.id)
            .filter(InvUnitValue.unit_id == InvUnit.id, InvUnitValue.field_id == field.id,
                    column_test).exists())


@dataclass(frozen=True)
class Chosen:
    """One filter in use: its address names, its value, what people read, and its SQL."""
    name: str
    value: str
    label: str
    word: str
    clause: object
    # Other address names that mean nothing once this filter is removed.
    takes: tuple[str, ...] = ()


def _place_option(container: InvContainer) -> str:
    """Name the place first: a closed select cuts off the end of a long choice."""
    top = top_of(container)
    name = display_name(container)
    return name if top is container else f"{name}, in {place_name(top)}"


def place_options() -> list[tuple[InvContainer, str]]:
    """Each active container and what a select calls it, ordered by full path."""
    places = (db.session.query(InvContainer).filter(InvContainer.is_active.is_(True))
              .options(selectinload(InvContainer.kind)).all())
    return [(c, _place_option(c)) for c in sorted(places, key=lambda c: path_text(c).casefold())]


@dataclass(frozen=True)
class Choices:
    """What each filter offers. The list keeps containers loaded, so paths need no more queries."""
    items: list
    places: list
    owners: list
    kinds: list

    @classmethod
    def load(cls) -> Choices:
        has_assets = db.session.query(InvUnit.item_id)
        owning = db.session.query(InvUnit.owner_department_id).filter(
            InvUnit.owner_department_id.isnot(None))
        typed = db.session.query(SupplyItem.gear_kind_id).filter(
            SupplyItem.gear_kind_id.isnot(None))
        return cls(
            items=db.session.query(SupplyItem).filter(SupplyItem.id.in_(has_assets))
            .order_by(SupplyItem.item_name, SupplyItem.id).all(),
            places=place_options(),
            owners=db.session.query(Department)
            .filter(or_(Department.is_active.is_(True), Department.id.in_(owning)),
                    Department.name != OWNER_DEFAULT).order_by(Department.name).all(),
            kinds=db.session.query(InvGearKind)
            .filter(or_(InvGearKind.is_active.is_(True), InvGearKind.id.in_(typed)))
            .order_by(InvGearKind.name).all())


class Filters:
    """The filters in the address. An unknown answer is dropped, never an error."""

    def __init__(self, args, choices: Choices):
        def raw(name):
            return (args.get(name) or "").strip()

        self.chosen: list[Chosen] = []
        self.day, self.fell_back = parse_since(raw("since"))
        self.start = since_start(self.day)
        if raw("q"):
            self._add("q", raw("q"), "Search", raw("q"), _search_condition(raw("q")))
        item = next((i for i in choices.items if i.id == _number(raw("item"))), None)
        if item is not None:
            self._add("item", item.id, "Item", item.item_name, InvUnit.item_id == item.id)
        self._read_place(raw("place"), choices)
        self._read_owner(raw("owner"), choices)
        self.show = raw("show") if raw("show") in STATUS_WORDS else ""
        if self.show:
            word = STATUS_WORDS[self.show]
            if self.show in DATED:
                word += f" since {local_day(self.start)}"
            self._add("show", self.show, "Status", word, check_filter(self.show, self.start),
                      takes=("since",))
        self.kind = next((k for k in choices.kinds if k.code == raw("kind")), None)
        self.fields = _filter_fields(self.kind)
        if self.kind is not None:
            self._add("kind", self.kind.code, "Asset type", self.kind.name,
                      SupplyItem.gear_kind_id == self.kind.id,
                      takes=tuple(f"f_{field.id}" for field in self.fields))
        for field in self.fields:
            answer = _field_answer(field, raw(f"f_{field.id}"))
            if answer is not None:
                self._add(f"f_{field.id}", answer[0], field.name, answer[1],
                          _value_matches(field, answer[0]))

    def _add(self, name, value, label, word, clause, takes=()):
        self.chosen.append(Chosen(name, str(value), label, word, clause, takes))

    def _read_place(self, raw: str, choices: Choices) -> None:
        if raw == NOT_PLACED:
            self._add("place", raw, "Location", "Not placed yet",
                      InvUnit.current_container_id.is_(None))
            return
        place = next((c for c, _ in choices.places if c.id == _number(raw)), None)
        if place is not None:
            self._add("place", place.id, "Location", display_name(place),
                      InvUnit.current_container_id.in_(contained_ids(place)))

    def _read_owner(self, raw: str, choices: Choices) -> None:
        rented = InvUnit.ownership == INV_OWNERSHIP_RENTED
        if raw == RENTED:
            self._add("owner", raw, "Owner", "Rented", rented)
        elif raw == FESTOPS:
            self._add("owner", raw, "Owner", OWNER_DEFAULT,
                      ~rented & InvUnit.owner_department_id.is_(None))
        else:
            owner = next((d for d in choices.owners if d.id == _number(raw)), None)
            if owner is not None:
                self._add("owner", owner.id, "Owner", owner.name,
                          ~rented & (InvUnit.owner_department_id == owner.id))

    @property
    def values(self) -> dict[str, str]:
        return {c.name: c.value for c in self.chosen}

    def args(self, without: Chosen | None = None, **changes) -> dict[str, str]:
        """Address arguments for these filters, for links and hidden form boxes."""
        out = {}
        for chosen in self.chosen:
            out[chosen.name] = chosen.value
            if chosen.name == "show":
                out |= self._since_args()
        if "show" not in out:
            out |= self._since_args()
        if without is not None:
            for name in (without.name, *without.takes):
                out.pop(name, None)
        return out | changes

    def _since_args(self) -> dict[str, str]:
        return {} if self.day == default_since() else {"since": self.day.isoformat()}

    def query(self, with_status: bool = True):
        """Assets matching every filter. Retired ones are left out unless Status asks for them."""
        query = db.session.query(InvUnit).join(SupplyItem, SupplyItem.id == InvUnit.item_id)
        query = query.filter(*(c.clause for c in self.chosen if with_status or c.name != "show"))
        if with_status and self.show != "retired":
            query = query.filter(InvUnit.condition != INV_CONDITION_RETIRED)
        return query

    def left_out(self, total: int) -> tuple[int, int]:
        """(retired assets the other filters match, assets the filters do not match)."""
        retired = 0
        if self.show != "retired":
            retired = (self.query(with_status=False)
                       .filter(InvUnit.condition == INV_CONDITION_RETIRED).count())
        return retired, db.session.query(InvUnit).count() - total - retired


def _unit_rows(units: list[InvUnit]) -> list[dict]:
    ids = [u.id for u in units]
    counts = (dict(db.session.query(InvFlag.unit_id, func.count(InvFlag.id))
                   .filter(InvFlag.unit_id.in_(ids), InvFlag.resolved_at.is_(None))
                   .group_by(InvFlag.unit_id).all()) if ids else {})
    preps = latest_check_rows(ids)
    seen = last_seen_dates(ids)
    rows = []
    for u in units:
        prep = preps.get(u.id)
        word = check_word(prep)
        rows.append({
            "unit": u, "number": unit_code(u), "open_flags": counts.get(u.id, 0),
            "check_word": CHECK_WORDS.get(word, ""),
            "checked_at": prep.created_at if word else None,
            "seen_at": seen.get(u.id),
            "checked_day": local_day(prep.created_at) if word else "",
            "seen_day": local_day(seen[u.id]) if u.id in seen else "",
            "where": display_name(u.current_container) if u.current_container else "Not placed yet"})
    return rows


def _cost_cells(unit: InvUnit, with_cost: bool) -> list[str]:
    if not with_cost:
        return []
    cents = unit.purchase_cost_cents
    return ["" if cents is None else f"{cents // 100}.{cents % 100:02d}"]


def _owner_cell(unit: InvUnit) -> str:
    if is_rented(unit):
        return f"Rented from {unit.vendor_name}" if unit.vendor_name \
            else "Rented, vendor not recorded"
    return owner_name(unit)


def _csv_rows(rows: list[dict], with_cost: bool) -> list[list]:
    return [[r["unit"].name or "", r["number"] or "", r["unit"].item.item_name,
             unit_model(r["unit"]) or "", r["check_word"] or "Never",
             local_iso(r["checked_at"]) if r["checked_at"] else "",
             local_iso(r["seen_at"]) if r["seen_at"] else "",
             CONDITION_WORDS.get(r["unit"].condition, r["unit"].condition), r["where"],
             r["open_flags"], _owner_cell(r["unit"]),
             r["unit"].manufacturer or "", r["unit"].purchase_date or "",
             *_cost_cells(r["unit"], with_cost)]
            for r in rows]


def _csv(filters: Filters, found: list[InvUnit]):
    with_cost = is_inventory_admin(get_user_ctx())
    return csv_response(
        f"assets-{local_today():%Y-%m-%d}.csv",
        ["Name", "Number", "Item", "Model number", "Last checked",
         "Last checked at", "Last seen", "Condition", "Where", "Open flags",
         "Owner", "Manufacturer", "Purchase date", *([COST_KEY] if with_cost else [])],
        _csv_rows(_unit_rows(found), with_cost))


@inventory_bp.get("/admin/units")
@require_inventory_operator
def units():
    choices = Choices.load()
    filters = Filters(request.args, choices)
    query = filters.query()
    # NULLs sort first on SQLite and last on PostgreSQL; nulls_last() makes both agree.
    ordered = query.order_by(InvUnit.name_sort.asc().nulls_last(), InvUnit.id).options(*_ROW_LOADS)
    if request.args.get("format") == "csv":
        return _csv(filters, ordered.all())
    total = query.count()
    page, pages = page_of(total, PAGE_SIZE)
    retired, unmatched = filters.left_out(total)
    return render_inventory_page(
        "inventory/units.html", filters=filters, values=filters.values, choices=choices,
        rows=_unit_rows(ordered.limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE).all()),
        total=total, page=page, pages=pages, first=(page - 1) * PAGE_SIZE + 1,
        retired=retired, unmatched=unmatched,
        counted=query.filter(counted_units()).count(),
        checked=query.filter(check_filter("checked", filters.start)).count(),
        broken=query.filter(check_filter("broken", filters.start)).count(),
        since_word=local_day(filters.start), today=local_today().isoformat(),
        status_words=STATUS_WORDS, condition_words=CONDITION_WORDS,
        condition_pills=CONDITION_PILLS, owner_name=owner_name, unit_model=unit_model,
        new_owners=owner_choices())


@dataclass(frozen=True)
class OwnerChange:
    """Setting one owner on everything a set of filters found."""
    filters: Filters
    new_value: str
    new_name: str
    department_id: int | None
    found: list[InvUnit]

    @property
    def owned(self) -> list[InvUnit]:
        return [u for u in self.found if not is_rented(u)]

    @property
    def changing(self) -> list[InvUnit]:
        return [u for u in self.owned if u.owner_department_id != self.department_id]

    @property
    def rented(self) -> int:
        return len(self.found) - len(self.owned)

    @property
    def seen(self) -> str:
        """A digest of each asset and its owner, so a swap that keeps the count still shows."""
        rows = sorted((u.id, u.owner_department_id or 0, u.ownership) for u in self.found)
        return hashlib.sha256(repr(rows).encode()).hexdigest()

    @property
    def args(self) -> dict[str, str]:
        return self.filters.args(new_owner=self.new_value)


def _read_owner_change(lock: bool = False) -> OwnerChange | None:
    """Read the change from the address, or flash why it cannot be made and return None."""
    filters = Filters(request.args, Choices.load())
    raw = (request.args.get("new_owner") or "").strip()
    department = next((d for d in owner_choices() if d.id == _number(raw)), None)
    if not filters.chosen:
        flash("Pick a filter first, so this does not change every asset.", "error")
        return None
    if department is None and raw != FESTOPS:
        flash("Pick an owner from the list.", "error")
        return None
    query = filters.query().options(selectinload(InvUnit.owner_department))
    if lock:
        # Locked in id order, so two admins saving at once cannot block each other.
        ids = [row.id for row in filters.query().with_entities(InvUnit.id)]
        query = (db.session.query(InvUnit).filter(InvUnit.id.in_(ids)).order_by(InvUnit.id)
                 .options(selectinload(InvUnit.owner_department))
                 .with_for_update().populate_existing())
    else:
        query = query.order_by(InvUnit.name_sort.asc().nulls_last(), InvUnit.id)
    return OwnerChange(filters, raw, department.name if department else OWNER_DEFAULT,
                       department.id if department else None, query.all())


def _back_to_list():
    return redirect(url_for("inventory.units",
                            **Filters(request.args, Choices.load()).args()))


@inventory_bp.get("/admin/units/owner")
@require_inventory_admin
def units_owner():
    change = _read_owner_change()
    if change is None:
        return _back_to_list()
    return render_inventory_page(
        "inventory/units_owner.html", change=change, changing=change.changing,
        already=len(change.owned) - len(change.changing), names_shown=NAMES_SHOWN,
        owner_name=owner_name, unit_code=unit_code)


@inventory_bp.post("/admin/units/owner")
@require_inventory_admin
def units_set_owner():
    change = _read_owner_change(lock=True)
    if change is None:
        return _back_to_list()
    if request.form.get("seen") != change.seen:
        args = change.args
        db.session.rollback()
        flash("The list changed, so nothing was saved. Check it and save again.", "error")
        return redirect(url_for("inventory.units_owner", **args))
    user_id, changing = admin_actor().user_id, change.changing
    for unit in changing:
        record_unit_change(unit.id, ACTION_FIELDS,
                           {"owner": {"old": owner_name(unit), "new": change.new_name}}, user_id)
        unit.owner_department_id = change.department_id
    message = f"Set the owner of {_count(len(changing))} to {change.new_name}."
    if change.rented:
        message += f" {_count(change.rented, 'rented asset')} {_was(change.rented)} skipped."
    db.session.commit()
    flash(message, "success")
    return _back_to_list()


def _count(number: int, noun: str = "asset") -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _was(number: int) -> str:
    return "was" if number == 1 else "were"
