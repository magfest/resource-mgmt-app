"""The facts the asset page shows for one unit."""
import pytest

from app import db
from app.inventory.ledger import (
    Actor, add_identifier, add_unit, create_container, move_unit, retire_identifier,
)
from app.inventory.unit_about import (
    added_line, check_line, detail_groups, find_by_rows, placed_line, where_sentence,
)
from tests.inventory.helpers import print_codes

ACTOR = Actor(user_id="test:invadmin")


@pytest.fixture
def places(inv):
    print_codes("P8S9", "C8SM", "C8SN")
    warehouse = create_container("P8S9", inv.kinds["LOCATION"], ACTOR, name="Warehouse")
    pallet = create_container("C8SM", inv.kinds["PALLET"], ACTOR, parent=warehouse,
                              name="Pallet 3")
    unnamed = create_container("C8SN", inv.kinds["PALLET"], ACTOR, parent=warehouse)
    db.session.commit()
    return warehouse, pallet, unnamed


def _unit(inv, container=None, name=None, ids=(("FESTOPS_LABEL", "A8S9"),)):
    unit = add_unit(inv.laptop, container, ACTOR, list(ids), name=name)
    db.session.commit()
    return unit


def test_where_on_a_pallet(inv, places):
    unit = _unit(inv, places[1])
    assert where_sentence(unit) == "Pallet 3 (C8SM), in the Warehouse"


def test_where_directly_in_the_warehouse(inv, places):
    unit = _unit(inv, places[0])
    assert where_sentence(unit) == "In the Warehouse, exact location not assigned"


def test_where_with_no_container(inv, places):
    assert where_sentence(_unit(inv)) == "Not placed yet"


def test_where_in_an_unnamed_pallet(inv, places):
    unit = _unit(inv, places[2])
    assert where_sentence(unit).startswith("C8SN, in the Warehouse")


def test_check_line_never_checked(inv):
    assert check_line(_unit(inv)) == {"word": None, "text": "Never"}


def test_detail_rows_for_a_bare_asset(inv):
    unit = _unit(inv)
    assert detail_groups(unit) == [
        ("Every asset", [("Item", "Laptop"), ("Asset type", "Not set"), ("Manufacturer", ""),
                         ("Model", ""), ("Purchase date", "")]),
        ("Tags and numbers", find_by_rows(unit) + [
            ("Asset tag", ""), ("Serial number", ""), ("MAC address", "")]),
        ("Set on the item", [("Needs an asset tag", "No"), ("Check", "Works or Broken")])]


def test_details_say_which_asset_type_they_come_from(inv):
    from app.inventory.unit_fields import set_unit_value
    from tests.inventory.helpers import seed_gear_kind
    old = seed_gear_kind("TV", "TV", [("SIZE", "Size", "NUMBER", "in")])
    new = seed_gear_kind("LAPTOP", "Laptop", [("OS", "System", "TEXT", None),
                                              ("RAM", "Memory", "TEXT", None)])
    inv.laptop.gear_kind_id = new.id
    unit = _unit(inv)
    set_unit_value(unit, old.fields[0], "50")
    set_unit_value(unit, new.fields[0], "Linux")
    groups = dict(detail_groups(unit))
    assert groups["From the Laptop type"] == [("System", "Linux"), ("Memory", "")]
    assert groups["From an earlier asset type"] == [("Size", "50 in")]


def test_detail_rows_name_the_gear_type_checklist_and_tag_rule(inv):
    from app.models import InvCheckItem
    from tests.inventory.helpers import seed_gear_kind
    inv.laptop.gear_kind_id = seed_gear_kind("LAPTOP", "Laptop", []).id
    inv.laptop.needs_asset_tag = True
    db.session.add_all([InvCheckItem(item_id=inv.laptop.id, position=1, prompt="Powers on?",
                                     missing_means="FAIL"),
                        InvCheckItem(item_id=inv.laptop.id, position=2, prompt="Charger?",
                                     missing_means="NOTE"),
                        InvCheckItem(item_id=inv.laptop.id, position=3, prompt="Old line",
                                     missing_means="FAIL", is_active=False)])
    db.session.commit()
    rows = dict(row for _, rows in detail_groups(_unit(inv)) for row in rows)
    assert rows["Asset type"] == "Laptop"
    assert rows["Needs an asset tag"] == "Yes"
    assert rows["Check"] == "2 checklist lines"


def test_detail_rows_for_a_rental(inv):
    unit = _unit(inv)
    unit.ownership = "RENTED"
    unit.rental_reference = "ORD-0001"
    groups = dict(detail_groups(unit, show_cost=True))
    assert ("Rental reference", "ORD-0001") in groups["Every asset"]
    assert not {"Purchase date", "Purchase cost"} & set(dict(groups["Every asset"]))
    assert ("Vendor tag", "") in groups["Tags and numbers"]


def test_added_line_uses_the_oldest_movement(inv, places):
    assert added_line(_unit(inv, places[1])).startswith("Added ")
    assert " by " in added_line(_unit(inv, places[1], ids=(("FESTOPS_LABEL", "A8SA"),)))


def test_find_by_rows_words_and_order(inv):
    unit = _unit(inv, name="Invented TV", ids=(
        ("MAGFEST_TAG", "FEST90001"), ("SERIAL", "SN0TEST1"), ("VENDOR_TAG", "VT-1")))
    old = add_identifier(unit, "SERIAL", "SN0OLD")
    retire_identifier(old)
    db.session.commit()
    assert find_by_rows(unit) == [
        ("Name", "Invented TV"), ("Asset tag", "FEST90001"), ("Vendor tag", "VT-1"),
        ("Serial number", "SN0TEST1")]


def test_placed_line(inv, places):
    unit = _unit(inv)
    move_unit(unit, places[1], ACTOR)
    db.session.commit()
    line = placed_line(unit)
    assert line.startswith("Placed ")
    assert line.endswith(" by Invadmin")
