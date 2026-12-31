"""Unit station rules: finding by digits, numbering, one-pass finish and pallet placement."""
from datetime import datetime

import pytest

from app import db
from app.inventory.checks import finish_check, open_check
from app.inventory.devices import enroll_device
from app.inventory.ledger import Actor, InventoryError, add_identifier, add_unit, move_unit
from app.inventory.printing import unit_number
from app.inventory.receive import label_job
from app.inventory.unit_station import (
    digit_candidates, finish_unit, give_unit_number, needs_info_label, number_refusal,
    place_last, unit_card,
)
from app.models import EventCycle, InvCheck, InvPrinter, InvPrintRoute
from app.models.constants import (
    INV_CHECK_FAILED, INV_CHECK_VOIDED, INV_CONDITION_REPAIR, INV_CONDITION_RETIRED,
    INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG, INV_JOB_FAILED, INV_JOB_OWNED_UNIT,
    INV_OWNERSHIP_RENTED, INV_STATION_UNIT,
)
from tests.inventory.helpers import make_container

ACTOR = Actor(user_id="test:operator")


@pytest.fixture
def event(inv):
    cycle = EventCycle(code="SMF2027", name="SMF 2027", is_active=True, is_default=True)
    db.session.add(cycle)
    db.session.flush()
    return cycle


@pytest.fixture
def printer(inv):
    station, _ = enroll_device("Print PC", "test:invadmin", station_code="PRINT")
    station.last_seen_at = datetime.utcnow()
    p = InvPrinter(name="Perm", dpi=203, width_in=2, height_in=3,
                   device_id=station.id, device_name="Perm")
    db.session.add(p)
    db.session.flush()
    db.session.add(InvPrintRoute(job_type=INV_JOB_OWNED_UNIT, printer_id=p.id))
    db.session.commit()
    return p


@pytest.fixture
def warehouse(inv):
    return make_container(inv, "CW01", kind="LOCATION", name="Warehouse")


def _units(inv, *names):
    units = [add_unit(inv.laptop, None, ACTOR, [], name=n) for n in names]
    db.session.commit()
    return units


def _numbered(inv, name="TV-X-050"):
    unit = _units(inv, name)[0]
    add_identifier(unit, INV_IDENT_MAGFEST_TAG, "FEST91050")
    give_unit_number(unit)
    db.session.commit()
    return unit


def _check(unit, event):
    return open_check(unit, INV_STATION_UNIT, ACTOR, event)


def test_digits_match_the_number_part_exactly(inv):
    tv3, tv13, tv30 = _units(inv, "TV-X-003", "TV-X-013", "TV-X-030")
    assert digit_candidates("3") == [tv3]
    assert digit_candidates("003") == [tv3]


def test_digits_ignore_non_digit_input(inv):
    _units(inv, "TV-X-003")
    assert digit_candidates("") == []
    assert digit_candidates("0") == []
    assert digit_candidates("3a") == []


def test_digits_skip_units_that_have_an_a_number(inv):
    unit = _units(inv, "TV-X-004")[0]
    give_unit_number(unit)
    assert digit_candidates("4") == []


def test_digits_find_a_tagged_asset_with_no_a_number(inv):
    unit = _units(inv, "TV-X-009")[0]
    add_identifier(unit, INV_IDENT_MAGFEST_TAG, "FEST90009")
    assert digit_candidates("9") == [unit]


def test_digits_skip_units_with_a_u_label_and_retired_units(inv):
    labelled, retired = _units(inv, "TV-X-005", "TV-X-006")
    add_identifier(labelled, INV_IDENT_FESTOPS_LABEL, "A005")
    retired.condition = INV_CONDITION_RETIRED
    db.session.commit()
    assert digit_candidates("5") == [] and digit_candidates("6") == []


def test_number_refusal_messages(inv):
    unit = _units(inv, "TV-X-007")[0]
    assert number_refusal(unit) is None
    unit.ownership = INV_OWNERSHIP_RENTED
    assert number_refusal(unit) == "A rented asset gets no number yet."
    unit.ownership = "OWNED"
    add_identifier(unit, INV_IDENT_MAGFEST_TAG, "FEST90007")
    assert number_refusal(unit) is None
    give_unit_number(unit)
    assert number_refusal(unit) == "This asset already has a number."
    unit.condition = INV_CONDITION_RETIRED
    assert number_refusal(unit) == "A retired asset cannot be given a number."


def test_give_unit_number_adds_a_u_label_once(inv):
    unit = _units(inv, "TV-X-008")[0]
    code = give_unit_number(unit)
    assert code[0] == "A" and len(code) == 4
    with pytest.raises(InventoryError, match="already has a number"):
        give_unit_number(unit)


def test_info_label_needed_when_never_printed(inv, printer):
    assert needs_info_label(_numbered(inv)) is True


def test_unnumbered_unit_needs_no_info_label(inv):
    assert needs_info_label(_units(inv, "TV-X-009")[0]) is False


def test_info_label_not_queued_twice_while_waiting(inv, printer):
    unit = _numbered(inv)
    label_job(unit, ACTOR, None)
    assert needs_info_label(unit) is False


def test_failed_print_counts_as_not_printed(inv, printer):
    unit = _numbered(inv)
    label_job(unit, ACTOR, None).status = INV_JOB_FAILED
    assert needs_info_label(unit) is True


def test_changed_details_need_a_new_label(inv, printer):
    unit = _numbered(inv)
    label_job(unit, ACTOR, None)
    unit.name = "TV-X-051"
    assert needs_info_label(unit) is True


def test_finish_places_the_unit_home_and_queues_its_label(inv, event, printer, warehouse):
    unit = _numbered(inv)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    assert out["placed"] == "Warehouse" and out["label"] == "queued"
    assert out["code"] == unit_number(unit) and out["name"] == "TV-X-050"
    assert unit.current_container_id == warehouse.id


def test_finish_keeps_a_unit_already_on_a_pallet_inside_home(inv, event, printer, warehouse):
    pallet = make_container(inv, "CP05", parent=warehouse)
    unit = _numbered(inv)
    finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    move_unit(unit, pallet, ACTOR)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    assert unit.current_container_id == pallet.id
    assert out["placed"] == "Warehouse"


def test_finish_moves_a_unit_from_outside_home(inv, event, printer, warehouse):
    elsewhere = make_container(inv, "CW02", kind="LOCATION", name="Other site")
    unit = _numbered(inv)
    move_unit(unit, elsewhere, ACTOR)
    finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    assert unit.current_container_id == warehouse.id


def test_second_finish_does_not_queue_a_second_label(inv, event, printer, warehouse):
    unit = _numbered(inv)
    finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse)
    assert out["label"] == "none"


def test_retired_unit_is_not_placed_and_gets_no_label(inv, event, printer, warehouse):
    unit = _numbered(inv)
    code = unit_number(unit)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse,
                      failed_condition=INV_CONDITION_RETIRED)
    assert out["placed"] is None and out["label"] == "none"
    assert out["code"] == code and unit_number(unit) is None
    assert unit.current_container_id is None


def test_broken_needs_no_note(inv, event, printer, warehouse):
    unit = _numbered(inv)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse,
                      failed_condition=INV_CONDITION_REPAIR)
    assert out["status"] == INV_CHECK_FAILED and out["condition"] == INV_CONDITION_REPAIR


def test_repair_is_placed_home_and_labelled(inv, event, printer, warehouse):
    unit = _numbered(inv)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=warehouse,
                      failed_condition=INV_CONDITION_REPAIR)
    assert out["placed"] == "Warehouse" and out["label"] == "queued"
    assert unit.current_container_id == warehouse.id


def test_no_printer_route_keeps_the_check_and_reports_the_error(inv, event, warehouse):
    unit = _numbered(inv)
    check = _check(unit, event)
    out = finish_unit(check, {}, ACTOR, home=warehouse)
    db.session.commit()
    assert "No printer is set" in out["label"]
    assert db.session.get(InvCheck, check.id).status == "PASSED"
    assert unit.current_container_id == warehouse.id


def test_finish_without_a_home_leaves_the_unit_where_it_is(inv, event, printer):
    unit = _numbered(inv)
    out = finish_unit(_check(unit, event), {}, ACTOR, home=None)
    assert out["placed"] is None and unit.current_container_id is None


def _finished(inv, event, name, tag):
    unit = _units(inv, name)[0]
    add_identifier(unit, INV_IDENT_MAGFEST_TAG, tag)
    finish_check(_check(unit, event), {}, ACTOR)
    db.session.commit()
    return unit


def test_place_last_puts_the_last_unit_on_the_pallet(inv, event):
    unit = _finished(inv, event, "TV-X-060", "FEST91060")
    pallet = make_container(inv, "C002", name="Pallet 1")
    assert place_last(ACTOR, "C002", unit.id) == "Pallet 1"
    assert unit.current_container_id == pallet.id


def test_place_last_refuses_a_unit_that_is_not_the_last_one(inv, event):
    first = _finished(inv, event, "TV-X-061", "FEST91061")
    _finished(inv, event, "TV-X-062", "FEST91062")
    make_container(inv, "C002")
    with pytest.raises(InventoryError, match="Scan the asset again"):
        place_last(ACTOR, "C002", first.id)


def test_place_last_refuses_once_the_next_unit_is_open(inv, event):
    first = _finished(inv, event, "TV-X-066", "FEST91066")
    second = _units(inv, "TV-X-067")[0]
    _check(second, event)
    make_container(inv, "C002")
    with pytest.raises(InventoryError, match="Scan the asset again"):
        place_last(ACTOR, "C002", first.id)
    assert first.current_container_id is None


def test_place_last_refuses_a_unit_another_scanner_finished(inv, event):
    unit = _finished(inv, event, "TV-X-068", "FEST91068")
    make_container(inv, "C002")
    with pytest.raises(InventoryError, match="Scan the asset again"):
        place_last(Actor(user_id="test:invadmin"), "C002", unit.id)
    assert unit.current_container_id is None


def test_place_last_ignores_a_voided_check(inv, event):
    first = _finished(inv, event, "TV-X-063", "FEST91063")
    second = _finished(inv, event, "TV-X-064", "FEST91064")
    InvCheck.query.filter_by(unit_id=second.id).one().status = INV_CHECK_VOIDED
    db.session.commit()
    make_container(inv, "C002")
    place_last(ACTOR, "C002", first.id)


def test_place_last_refuses_a_retired_unit(inv, event):
    unit = _numbered(inv)
    finish_unit(_check(unit, event), {}, ACTOR, home=None, failed_condition=INV_CONDITION_RETIRED)
    make_container(inv, "C002")
    with pytest.raises(InventoryError, match="A retired asset is not placed."):
        place_last(ACTOR, "C002", unit.id)


def test_place_last_raises_the_container_refusal(inv, event):
    unit = _finished(inv, event, "TV-X-065", "FEST91065")
    with pytest.raises(InventoryError):
        place_last(ACTOR, "C9RF", unit.id)


def test_open_check_needs_no_check_station(inv, event):
    unit = _units(inv, "TV-X-070")[0]
    assert inv.laptop.check_station is None
    assert _check(unit, event).station_code == "UNIT"


def test_unit_card(inv):
    unit = _numbered(inv)
    card = unit_card(unit)
    assert card["unit_id"] == unit.id and card["name"] == "TV-X-050"
    assert card["type"] == "Laptop" and card["code"] == unit_number(unit)
    assert set(card) == {"unit_id", "name", "type", "spec", "code", "asset_tag_required"}
    assert card["asset_tag_required"] is False
    unit.item.needs_asset_tag = True
    # The unit already holds a MAGFest tag, so none is asked for.
    assert unit_card(unit)["asset_tag_required"] is False


def test_give_unit_number_registers_the_code_for_the_unit(inv):
    from app.inventory.labels import lookup
    unit = _units(inv, "TV-X-010")[0]
    code = give_unit_number(unit)
    row = lookup(code)
    assert (row.prefix, row.status, row.entity_type, row.entity_id) == ("A", "ACTIVE", "UNIT", unit.id)


def test_tag_required_type_no_longer_blocks_an_a_number(inv):
    unit = _units(inv, "TV-X-011")[0]
    unit.item.needs_asset_tag = True
    assert number_refusal(unit) is None
    assert give_unit_number(unit).startswith("A")


def test_a_tagged_asset_is_not_asked_for_another_tag(inv):
    unit = _units(inv, "TV-X-012")[0]
    unit.item.needs_asset_tag = True
    assert unit_card(unit)["asset_tag_required"] is True
    add_identifier(unit, INV_IDENT_MAGFEST_TAG, "FEST90012")
    assert unit_card(unit)["asset_tag_required"] is False
