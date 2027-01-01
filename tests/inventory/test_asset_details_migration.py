"""Data steps of migration as7d4k2w9m3x: typed fields move to columns, and back on downgrade."""
import importlib.util
from pathlib import Path

import pytest

from app import db
from app.inventory.notes import unit_notes
from app.models import (
    EventCycle, InvField, InvModelDefault, InvRentalLine, InvRentalOrder, InvUnit, InvUnitValue,
)
from tests.inventory.helpers import seed_gear_kind

_PATH = (Path(__file__).resolve().parents[2]
         / "migrations/versions/as7d4k2w9m3x_asset_owner_and_details.py")


def _run(step):
    spec = importlib.util.spec_from_file_location("as7d4k2w9m3x", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    db.session.commit()
    getattr(mod, step)(db.session.connection())
    db.session.commit()
    db.session.expire_all()


@pytest.fixture
def kinds(inv):
    model = ("MODEL", "Model", "TEXT", None)
    made = {"TV": seed_gear_kind("TV", "TV", [model, ("BRAND", "Brand", "TEXT", None),
                                              ("SIZE", "Size", "NUMBER", "in")]),
            "PRINTER": seed_gear_kind("PRINTER", "Printer", [model])}
    inv.laptop.gear_kind_id = made["TV"].id
    db.session.commit()
    return made


def _field(kind, code):
    return next(f for f in kind.fields if f.code == code)


def _unit(inv, name, *values, **columns):
    unit = InvUnit(item_id=inv.laptop.id, name=name, name_key=name.lower(), **columns)
    db.session.add(unit)
    db.session.flush()
    for field, text in values:
        db.session.add(InvUnitValue(unit_id=unit.id, field_id=field.id, text_value=text))
    return unit


def _default(inv, field, text):
    db.session.add(InvModelDefault(item_id=inv.laptop.id, field_id=field.id, text_value=text))


def test_values_move_and_the_fields_turn_off(inv, kinds):
    tv = kinds["TV"]
    unit = _unit(inv, "TV 1", (_field(tv, "MODEL"), " M-250 "), (_field(tv, "BRAND"), "Vendor A"))
    size = InvUnitValue(unit_id=unit.id, field_id=_field(tv, "SIZE").id, number_value=50)
    db.session.add(size)
    _run("_move_values")
    assert (unit.model, unit.manufacturer) == ("M-250", "Vendor A")
    assert [v.field.code for v in InvUnitValue.query] == ["SIZE"]
    assert {f.code for f in InvField.query.filter_by(is_active=True)} == {"SIZE"}
    assert unit_notes(unit.id) == []


def test_the_current_types_model_wins_and_the_other_is_noted(inv, kinds):
    unit = _unit(inv, "TV 1", (_field(kinds["TV"], "MODEL"), "Current"),
                 (_field(kinds["PRINTER"], "MODEL"), "Older"))
    same = _unit(inv, "TV 2", (_field(kinds["TV"], "MODEL"), "Same"),
                 (_field(kinds["PRINTER"], "MODEL"), "Same"))
    _run("_move_values")
    assert unit.model == "Current" and same.model == "Same"
    assert [(n.body, n.source) for n in unit_notes(unit.id)] == [("Earlier model: Older", "EARLIER")]
    assert unit_notes(same.id) == []


def test_item_defaults_fill_blanks_then_go(inv, kinds):
    tv = kinds["TV"]
    _default(inv, _field(tv, "MODEL"), "Default model")
    _default(inv, _field(tv, "BRAND"), "Default maker")
    event = EventCycle(code="TST27", name="Test 2027", is_active=True)
    db.session.add(event)
    db.session.flush()
    order = InvRentalOrder(event_cycle_id=event.id, vendor_name="Vendor A", vendor_key="vendor a")
    db.session.add(order)
    db.session.flush()
    line = InvRentalLine(order_id=order.id, item_id=inv.laptop.id, model="Rented model",
                         expected_count=1, scan_mode="TAG")
    db.session.add(line)
    db.session.flush()
    blank = _unit(inv, "TV 1")
    own = _unit(inv, "TV 2", (_field(tv, "MODEL"), "Own"))
    rented = _unit(inv, "TV 3", ownership="RENTED", rental_line_id=line.id)
    _run("_move_values")
    assert [u.model for u in (blank, own, rented)] == ["Default model", "Own", None]
    assert [u.manufacturer for u in (blank, own, rented)] == ["Default maker", "Default maker", None]
    assert InvModelDefault.query.count() == 0


def test_a_second_run_and_an_empty_database_change_nothing(inv, kinds):
    unit = _unit(inv, "TV 1", (_field(kinds["TV"], "MODEL"), "M-250"),
                 (_field(kinds["PRINTER"], "MODEL"), "Older"))
    _run("_move_values")
    _run("_move_values")
    assert unit.model == "M-250" and len(unit_notes(unit.id)) == 1


def test_empty_tables(app):
    _run("_move_values")
    _run("_restore_values")


def test_names_get_their_sort_key(inv):
    unit = _unit(inv, "TV 12")
    db.session.flush()
    expected = unit.name_sort
    InvUnit.query.update({"name_sort": None})
    _run("_fill_sort")
    assert expected and unit.name_sort == expected


def test_downgrade_puts_the_values_back(inv, kinds):
    tv = kinds["TV"]
    unit = _unit(inv, "TV 1", (_field(tv, "MODEL"), "M-250"), (_field(tv, "BRAND"), "Vendor A"))
    _run("_move_values")
    _run("_restore_values")
    assert sorted((v.field.code, v.text_value) for v in unit.values) == [
        ("BRAND", "Vendor A"), ("MODEL", "M-250")]
    assert InvField.query.filter_by(is_active=False).count() == 0
