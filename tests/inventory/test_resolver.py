"""The scan resolver: one answer per scanned value, or a request to choose."""
from app import db
from app.inventory import labels
from app.inventory.ledger import Actor, add_unit, retire_identifier
from app.inventory.resolver import (
    KIND_AMBIGUOUS, KIND_CONTAINER, KIND_ITEM, KIND_UNIT, KIND_UNKNOWN,
    KIND_UNUSED, resolve,
)
from tests.inventory.helpers import print_codes, make_container

ACTOR = Actor(user_id="test:invadmin")


def test_labels_tags_and_serials_each_find_their_thing(inv):
    bin_ = make_container(inv, "C001", kind="BIN")
    tv = add_unit(inv.laptop, bin_, ACTOR, [("MAGFEST_TAG", "tech00412"), ("SERIAL", "SN4471")])
    assert resolve("c001").kind == KIND_CONTAINER
    assert resolve("c001").container == bin_
    assert resolve("TECH00412").unit == tv
    assert resolve("TECH412").kind == KIND_UNKNOWN
    assert resolve("sn4471").unit == tv


def test_a_festops_unit_label_finds_the_unit(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A001")])
    assert resolve(" a001 ").unit == unit


def test_letters_and_digits_serial_is_not_a_tag(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "ABC123")])
    result = resolve("ABC123")
    assert result.kind == KIND_UNIT and result.unit == unit


def test_shared_serial_is_ambiguous_and_unknown_says_so(inv):
    one = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "X1")])
    two = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "X1")])
    result = resolve("x1")
    assert result.kind == KIND_AMBIGUOUS and result.unit is None
    assert set(result.candidates) == {one, two}
    assert resolve("ZZZ999").kind == KIND_UNKNOWN


def test_a_vendor_tag_shared_by_two_vendors_is_ambiguous(inv):
    one = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "a")])
    two = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "b")])
    one.vendor_name, two.vendor_name = "Acme", "Other"
    db.session.flush()
    from app.inventory.ledger import add_identifier
    add_identifier(one, "VENDOR_TAG", "A1234")
    add_identifier(two, "VENDOR_TAG", "A1234")
    result = resolve("a1234")
    assert result.kind == KIND_AMBIGUOUS
    assert set(result.candidates) == {one, two}


def test_tag_outranks_a_serial_with_the_same_text(inv):
    tagged = add_unit(inv.laptop, None, ACTOR, [("MAGFEST_TAG", "T100")])
    add_unit(inv.laptop, None, ACTOR, [("SERIAL", "T100")])
    assert resolve("T100").unit == tagged


def test_mac_matches_with_any_separator(inv):
    unit = add_unit(inv.wap, None, ACTOR, [("MAC", "aa:bb:cc:dd:ee:ff")])
    assert resolve("AA-BB-CC-DD-EE-FF").unit == unit


def test_retired_identifiers_do_not_resolve(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("MAGFEST_TAG", "T200"), ("SERIAL", "S200")])
    for identifier in unit.identifiers:
        retire_identifier(identifier)
    assert resolve("T200").kind == KIND_UNKNOWN
    assert resolve("S200").kind == KIND_UNKNOWN


def test_a_retired_unit_label_is_not_offered_as_unused(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A001")])
    retire_identifier(unit.identifiers[0])
    assert resolve("A001").kind == KIND_UNKNOWN


def test_issued_unbound_label_is_unused_and_unissued_is_unknown(inv):
    print_codes("A001", "A002", "A003", "C001")
    result = resolve("A003")
    assert result.kind == KIND_UNUSED and result.prefix == "A"
    assert resolve("C001").prefix == "C"
    assert resolve("C9RF").kind == KIND_UNKNOWN
    assert resolve("").kind == KIND_UNKNOWN


def test_an_item_label_or_barcode_finds_the_item(inv):
    inv.pens.label_code = "Q001"
    inv.laptop.barcode = "012345678905"
    db.session.flush()
    assert resolve("q001").kind == KIND_ITEM
    assert resolve("q001").item == inv.pens
    assert resolve("012345678905").item == inv.laptop


def test_a_typed_label_resolves_to_its_canonical_code(inv):
    bin_ = make_container(inv, "C001", kind="BIN")
    assert resolve("c001").container == bin_
    print_codes("A001", "A002", "A003")
    result = resolve("A003")
    assert result.kind == KIND_UNUSED and result.code == "A003"


def test_a_serial_shaped_like_a_label_still_resolves(inv):
    bin_ = make_container(inv, "C001", kind="BIN")
    unit = add_unit(inv.laptop, bin_, ACTOR, [("SERIAL", "C10J")])
    assert resolve("C10J").unit == unit


def test_a_serial_and_mac_on_two_units_are_ambiguous(inv):
    bin_ = make_container(inv, "C001", kind="BIN")
    add_unit(inv.laptop, bin_, ACTOR, [("SERIAL", "AABBCCDDEEFF")])
    add_unit(inv.laptop, bin_, ACTOR, [("MAC", "AA:BB:CC:DD:EE:FF")])
    result = resolve("aa-bb-cc-dd-ee-ff")
    assert result.kind == KIND_AMBIGUOUS and len(result.candidates) == 2



def _alias(old, new, entity_type, entity_id, old_kind="LABEL"):
    from app.models import InvLabelAlias, InvLabelCode
    if db.session.get(InvLabelCode, new) is None:
        db.session.add(InvLabelCode(code=new, prefix=new[0], status="ACTIVE",
                                    entity_type=entity_type, entity_id=entity_id))
        db.session.flush()
    db.session.add(InvLabelAlias(old_code=old, old_kind=old_kind, entity_type=entity_type,
                                 entity_id=entity_id, new_code=new))
    db.session.flush()


def test_typed_code_variants_resolve_to_one_container(inv):
    container = make_container(inv, "C01J")
    for raw in ("C01J", "c01j", "CO1J", "C-01J", " c 0 1 j "):
        assert resolve(raw).container == container


def test_label_shaped_serial_still_finds_its_asset(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A001"), ("SERIAL", "C123")])
    assert resolve("C123").unit == unit


def test_an_a_code_finds_its_asset_typed_loosely(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A01J")])
    assert resolve("a-o1j").unit == unit


def test_a_q_code_finds_its_item(inv):
    inv.pens.label_code = "Q035"
    db.session.flush()
    assert resolve("q035").item == inv.pens


def test_unassigned_code_is_unused_with_its_prefix(inv):
    code = labels.mint("C", 1)[0]
    result = resolve(code.lower())
    assert (result.kind, result.code, result.prefix) == (KIND_UNUSED, code, "C")


def test_unassigned_rental_code_is_not_in_use(inv):
    code = labels.mint("R", 1)[0]
    result = resolve(code)
    assert result.kind == KIND_UNKNOWN and result.refusal == "R labels are not in use yet."


def test_retired_code_is_refused_by_name(inv):
    code = labels.issue("C", "CONTAINER", 99)
    labels.retire(code)
    result = resolve(code)
    assert result.kind == KIND_UNKNOWN
    assert result.refusal == f"{code} is retired. Ask an inventory admin."


def test_old_label_finds_its_entity_through_the_alias(inv):
    container = make_container(inv, "C01J")
    _alias("C-0050", "C01J", "CONTAINER", container.id)
    result = resolve("c-50")
    assert result.container == container and result.old_code == "C-0050"
    assert resolve("C01J").old_code is None


def test_old_shape_with_no_alias_is_no_longer_used(inv):
    result = resolve("U-00007")
    assert result.kind == KIND_UNKNOWN
    assert result.refusal == "This label is no longer used. Ask an inventory admin."


def test_tag_alias_rows_are_never_matched_by_a_scan(inv):
    from app.models import InvUnitIdentifier
    unit = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A001")])
    db.session.add(InvUnitIdentifier(unit_id=unit.id, kind="MAGFEST_TAG", value="FEST00001",
                                     normalized_value="FEST00001"))
    db.session.flush()
    _alias("FEST00001", "A001", "UNIT", unit.id, old_kind="TAG")
    result = resolve("FEST00001")
    assert result.unit == unit and result.old_code is None


def test_item_found_by_maker_barcode_still_resolves(inv):
    inv.pens.barcode = "012345678905"
    db.session.flush()
    assert resolve("012345678905").item == inv.pens


def test_a_scan_without_the_check_digit_finds_the_item(inv):
    inv.pens.barcode = "4006381333931"
    db.session.flush()
    assert resolve("400638133393").item == inv.pens


def test_a_full_scan_finds_an_item_saved_without_the_check_digit(inv):
    inv.pens.barcode = "03600029145"
    db.session.flush()
    assert resolve("036000291452").item == inv.pens


def test_an_exact_barcode_wins_over_one_that_differs_by_a_check_digit(inv):
    inv.pens.barcode = "036000291452"
    inv.laptop.barcode = "03600029145"
    db.session.flush()
    assert resolve("036000291452").item == inv.pens
    assert resolve("03600029145").item == inv.laptop
