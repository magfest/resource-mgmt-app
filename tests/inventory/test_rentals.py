"""Rental orders, R codes, and receiving rented assets one at a time."""
import pytest

from app import db
from app.inventory import labels
from app.inventory.checks import open_check
from app.inventory.ledger import (
    Actor, InventoryError, add_unit, replace_number, set_condition,
)
from app.inventory.printing import fields_for_unit
from app.inventory.receive import AlreadyReceived, undo_receive
from app.inventory.rentals import (
    add_line, check_code, create_order, open_lines, received_counts, receive_rental,
)
from app.inventory.resolver import KIND_AMBIGUOUS, KIND_UNIT, KIND_UNKNOWN, resolve
from app.inventory.unit_about import detail_rows
from app.inventory.unit_station import finish_unit, give_unit_number
from app.models import (
    EventCycle, InvLabelCode, InvModelDefault, InvPrintJob, InvUnit, InvUnitIdentifier,
    InvUnitValue,
)
from app.models.constants import INV_CODE_ENTITY_UNIT, INV_IDENT_FESTOPS_LABEL, INV_STATION_UNIT
from tests.inventory.helpers import make_container, route_printer, seed_gear_kind

ACTOR = Actor(user_id="test:operator")


@pytest.fixture
def event(inv):
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    db.session.add(event)
    db.session.commit()
    return event


def test_an_r_code_binds_to_an_asset_and_resolves(inv, event):
    code = labels.mint(labels.PREFIX_RENTAL, 1, event_cycle_id=event.id)[0]
    unit = InvUnit(item_id=inv.laptop.id)
    db.session.add(unit)
    db.session.flush()
    db.session.add(InvUnitIdentifier(unit_id=unit.id, kind=INV_IDENT_FESTOPS_LABEL,
                                     value=code, normalized_value=code))
    labels.bind(code, INV_CODE_ENTITY_UNIT, unit.id)
    found = resolve(code.lower())
    assert found.kind == KIND_UNIT and found.unit.id == unit.id
    assert db.session.get(InvLabelCode, code).event_cycle_id == event.id


def test_a_blank_r_label_is_still_not_in_use(inv, event):
    code = labels.mint(labels.PREFIX_RENTAL, 1)[0]
    assert resolve(code).refusal == "R labels are not in use yet."


def _line(event, item, vendor="Vendor A", mode="TAG", expected=200, model="Model X", reference="1234"):
    order = create_order(event.id, vendor, reference, None, "test:invadmin")
    line = add_line(order, item, model, expected, mode)
    db.session.commit()
    return line


def _receive(line, **kw):
    answer = receive_rental(line.id, ACTOR, **kw)
    db.session.commit()
    return answer


def _refused(line, match, **kw):
    with pytest.raises(InventoryError, match=match):
        receive_rental(line.id, ACTOR, **kw)
    db.session.rollback()


def _kinds(unit_id):
    unit = db.session.get(InvUnit, unit_id)
    return {i.kind: i.value for i in unit.identifiers if i.retired_at is None}


def test_a_vendor_tag_only_radio_is_received(inv, event):
    line = _line(event, inv.laptop)
    answer = _receive(line, tag="0001234")
    unit = db.session.get(InvUnit, answer["unit_id"])
    assert (unit.ownership, unit.condition) == ("RENTED", "IN_SERVICE")
    assert (unit.vendor_name, unit.rental_reference, unit.rental_line_id) == (
        "Vendor A", "1234", line.id)
    assert answer["code"].startswith("R")
    assert _kinds(unit.id) == {"FESTOPS_LABEL": answer["code"], "VENDOR_TAG": "0001234"}
    assert (answer["received"], answer["expected"], answer["label"]) == (1, 200, None)
    assert db.session.get(InvLabelCode, answer["code"]).event_cycle_id == event.id
    assert InvPrintJob.query.count() == 0


def test_tag_and_serial_are_both_stored(inv, event):
    answer = _receive(_line(event, inv.laptop, mode="BOTH"), tag="A0038", serial="ser-1")
    kinds = _kinds(answer["unit_id"])
    assert (kinds["VENDOR_TAG"], kinds["SERIAL"]) == ("A0038", "ser-1")


def test_a_repeat_tag_is_refused_in_any_case_or_spacing(inv, event):
    line = _line(event, inv.laptop)
    first = _receive(line, tag="A0038")
    with pytest.raises(AlreadyReceived) as refused:
        receive_rental(line.id, ACTOR, tag=" a0038 ")
    assert refused.value.already["code"] == first["code"]
    db.session.rollback()
    assert InvUnit.query.count() == 1


def test_a_bare_number_tag_keeps_its_zeros(inv, event):
    answer = _receive(_line(event, inv.laptop), tag="0001234")
    assert resolve("0001234").unit.id == answer["unit_id"]
    assert resolve("1234").kind == KIND_UNKNOWN and resolve("001234").kind == KIND_UNKNOWN


def test_a_tag_shared_with_another_vendor_is_flagged(inv, event):
    first = _receive(_line(event, inv.laptop), tag="0001234")
    second = _receive(_line(event, inv.wap, vendor="Vendor B"), tag="0001234")
    assert (first["shared"], second["shared"]) == (False, True)
    assert resolve("0001234").kind == KIND_AMBIGUOUS
    assert resolve(second["code"]).unit.id == second["unit_id"]


def test_a_repeat_serial_on_the_item_is_refused(inv, event):
    line = _line(event, inv.laptop, mode="SERIAL")
    _receive(line, serial="SER-1")
    with pytest.raises(AlreadyReceived):
        receive_rental(line.id, ACTOR, serial="ser-1")


@pytest.mark.parametrize("step", ["tag", "serial"])
def test_a_code_rms_already_uses_is_refused(inv, event, step):
    line = _line(event, inv.laptop, mode="BOTH")
    issued = labels.mint("C", 1)[0]
    add_unit(inv.wap, None, ACTOR, [("MAGFEST_TAG", "FEST00001")])
    inv.pens.barcode = "012345678905"
    db.session.commit()
    for code in (issued, "fest00001", "012345678905", "01234567890"):
        with pytest.raises(InventoryError, match="already used for something else in RMS"):
            check_code(line, step, code)
    with pytest.raises(InventoryError, match="sign-in card"):
        check_code(line, step, "OP-ABCDEFGHJKMN")
    with pytest.raises(InventoryError, match="longer than 64 characters"):
        check_code(line, step, "9" * 65)


def test_the_same_number_in_both_steps_is_refused(inv, event):
    _refused(_line(event, inv.laptop, mode="BOTH"), "same number as the vendor tag",
             tag="0001234", serial="0001234")


def test_no_tag_or_serial_needs_a_label(inv, event):
    line = _line(event, inv.laptop)
    _refused(line, "^No tag or serial. It needs a label.$", tag="  ")
    _refused(line, "printer", print_label=True)
    assert InvUnit.query.count() == 0
    route_printer("RENTED_UNIT")
    answer = _receive(line, print_label=True)
    job = InvPrintJob.query.one()
    assert (job.job_type, job.code, job.unit_id) == (
        "RENTED_UNIT", answer["code"], answer["unit_id"])
    assert answer["label"]["job_id"] == job.id


def test_more_than_expected_is_received(inv, event):
    line = _line(event, inv.laptop, expected=1)
    _receive(line, tag="1")
    assert _receive(line, tag="2")["received"] == 2


def test_undo_lowers_the_count_and_frees_the_tag(inv, event):
    line = _line(event, inv.laptop)
    undo_receive(_receive(line, tag="0001234")["unit_id"], ACTOR)
    db.session.commit()
    assert received_counts([line.id]) == {line.id: 0}
    assert _receive(line, tag="0001234")["received"] == 1


def test_vendor_spelling_is_reused(inv, event):
    _line(event, inv.laptop)
    again = _line(event, inv.laptop, vendor=" vendor   a ")
    assert again.order.vendor_name == "Vendor A"


def test_a_closed_rental_refuses_and_is_not_listed(inv, event):
    line = _line(event, inv.laptop)
    assert open_lines(event.id) == [line]
    line.order.closed_at = line.created_at
    db.session.commit()
    assert open_lines(event.id) == []
    _refused(line, "^That rental is closed.$", tag="1")


def test_add_line_refuses_bad_input(inv, event):
    order = create_order(event.id, "Vendor A", None, None, "test:invadmin")
    inv.wap.is_active = False
    for args in ((inv.pens, None, 5, "TAG"), (inv.wap, None, 5, "TAG"), (None, None, 5, "TAG"),
                 (inv.laptop, None, 0, "TAG"), (inv.laptop, None, None, "TAG"),
                 (inv.laptop, None, 5, "NOPE"), (inv.laptop, "M" * 65, 5, "TAG")):
        with pytest.raises(InventoryError):
            add_line(order, *args)
    with pytest.raises(InventoryError):
        create_order(event.id, "  ", None, None, "test:invadmin")


def test_the_line_model_prints_over_the_item_default(inv, event):
    kind = seed_gear_kind("LAPTOP", "Laptop", [("MODEL", "Model", "TEXT", None)])
    inv.laptop.gear_kind_id = kind.id
    db.session.add(InvModelDefault(item_id=inv.laptop.id, field_id=kind.fields[0].id,
                                   text_value="Default model"))
    line = _line(event, inv.laptop, model="Rented model")
    unit = db.session.get(InvUnit, _receive(line, tag="0001234")["unit_id"])
    fields = fields_for_unit(unit)
    assert ["Model", "Rented model"] in fields["rows"]
    assert ["Vendor tag", "Vendor A: 0001234"] in fields["rows"]
    assert ("Model", "Rented model") in detail_rows(unit)
    db.session.add(InvUnitValue(unit_id=unit.id, field_id=kind.fields[0].id,
                                text_value="Typed model"))
    db.session.commit()
    assert ["Model", "Typed model"] in fields_for_unit(unit)["rows"]
    assert [r for r in detail_rows(unit) if r[0] == "Model"] == [("Model", "Typed model")]


def test_finishing_a_check_on_a_rental_prints_nothing(inv, event):
    route_printer("OWNED_UNIT")
    route_printer("RENTED_UNIT", name="Removable")
    unit = db.session.get(InvUnit, _receive(_line(event, inv.laptop), tag="1")["unit_id"])
    home = make_container(inv, "P0HM", kind="LOCATION")
    finish_unit(open_check(unit, INV_STATION_UNIT, ACTOR, event), {}, ACTOR, home=home)
    assert InvPrintJob.query.count() == 0


def test_a_rental_back_in_service_gets_a_new_r_code(inv, event):
    answer = _receive(_line(event, inv.laptop), tag="1")
    unit = db.session.get(InvUnit, answer["unit_id"])
    set_condition(unit, "RETIRED")
    set_condition(unit, "IN_SERVICE")
    code = give_unit_number(unit)
    assert code.startswith("R") and code != answer["code"]
    assert db.session.get(InvLabelCode, code).event_cycle_id == event.id


def test_a_rental_refuses_an_a_label(inv, event):
    unit = db.session.get(InvUnit, _receive(_line(event, inv.laptop), tag="1")["unit_id"])
    with pytest.raises(InventoryError, match="^A rented asset keeps its R code.$"):
        replace_number(unit, INV_IDENT_FESTOPS_LABEL, labels.mint("A", 1)[0], ACTOR)
