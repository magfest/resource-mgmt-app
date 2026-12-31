"""Pick station rules: what each scan does to an order, a tote, and the stock."""
import re

import pytest

from app import db
from app.inventory.allocation import current_allocation
from app.inventory.ledger import Actor, InventoryError, add_stock, stock_quantity
from app.inventory.pick_scan import order_payload, pick_counted, pick_scan
from app.inventory.picking import REOPENED, pick_for
from app.models import (
    InvAllocation, InvMovement, InvPickEntry, InvPickTote, InvPrepStatus, SupplyOrderDetail,
)
from app.models.constants import INV_CONDITION_REPAIR, INV_PREP_CHECKED, INV_PREP_FAILED_CHECK
from tests.inventory.helpers import make_allocation, make_asset, make_container, supply_order

PICKER = Actor(user_id="test:operator")


def _lines(order):
    return sorted(order.lines, key=lambda line: line.line_number)


def _open(alloc, inv, lines, dept=None, event=None):
    """A finalized order with its pick, and an empty tote C01J on the order's event."""
    order = supply_order(alloc, dept or alloc.alpha, lines, event=event)
    pick = pick_for(order)
    tote = make_container(inv, "C01J", kind="BIN")
    db.session.flush()
    return order, pick, tote


def _active(pick, tote):
    """Add the tote to the pick the way a scan does, and return the tote code."""
    pick_scan(tote.label_code, pick.code, None, PICKER)
    return tote.label_code


def test_label_opens_order_and_changes_nothing(alloc, inv):
    order, pick, _ = _open(alloc, inv, [(inv.pens, 40)])
    answer = pick_scan(order.public_id.lower(), None, None, PICKER)
    assert answer["order"]["public_id"] == order.public_id
    assert answer["order"]["lines"] == [
        {"words": "Blue Pen", "needed": 40, "picked": 0, "kind": "COUNTED", "techops": False,
         "take": [], "untagged": 0, "category": "General"}]
    assert answer["tote"] is None and answer["message"] == "Order open."
    assert "pickup" not in answer["order"], "the team lead orders the work, not the scanner"
    assert pick.last_write_at is None and InvPickTote.query.count() == 0


def test_placeholder_item_scan_is_refused(alloc, inv):
    inv.pens.is_placeholder = True
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    inv.pens.label_code = "Q01A"
    db.session.flush()
    with pytest.raises(InventoryError, match="Blue Pen is not picked here."):
        pick_scan("Q01A", pick.code, code, PICKER)


def test_tote_on_no_order_needs_an_order_first(alloc, inv):
    _open(alloc, inv, [(inv.pens, 40)])
    with pytest.raises(InventoryError, match="Scan an order first"):
        pick_scan("C01J", None, None, PICKER)


def test_tote_joins_open_order_and_becomes_active(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    answer = pick_scan("c01j", pick.code, None, PICKER)
    assert answer["tote"] == "C01J" and answer["message"] == "C01J added to this order."
    row = InvPickTote.query.one()
    assert (row.pick_id, row.container_id, row.event_cycle_id) == (
        pick.id, tote.id, alloc.event.id)
    assert pick.last_write_at is not None
    # Scanned again with no order open, the tote reopens its order.
    again = pick_scan("C01J", None, None, PICKER)
    assert again["order"]["public_id"] == order.public_id and again["tote"] == "C01J"
    assert again["message"] == "Order open. Destination Loc: C01J."
    assert pick_scan("C01J", pick.code, None, PICKER)["message"] == "Destination Loc: C01J."


def _two_orders(alloc, inv):
    """Order A picking into C01J with one pen in it, and order B owning tote C01K."""
    inv.pens.label_code = "Q0PN"
    first, a_pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(a_pick, tote)
    pick_counted(a_pick.code, code, _lines(first)[0].id, 1, PICKER)
    b_pick = pick_for(supply_order(alloc, alloc.beta, [(inv.pens, 5)]))
    make_container(inv, "C01K", kind="BIN")
    pick_scan("C01K", b_pick.code, None, PICKER)
    return a_pick, b_pick


def test_tote_of_another_order_switches(alloc, inv):
    a_pick, b_pick = _two_orders(alloc, inv)
    answer = pick_scan("C01K", a_pick.code, "C01J", PICKER)
    assert answer["order"]["public_id"] == b_pick.code and answer["tote"] == "C01K"
    assert answer["message"] == (
        f"Switched to {b_pick.code}. Destination Loc: C01K. {a_pick.code} is still open.")
    assert InvPickTote.query.count() == 2


def test_order_label_switch_names_the_open_order(alloc, inv):
    a_pick, b_pick = _two_orders(alloc, inv)
    answer = pick_scan(b_pick.code, a_pick.code, "C01J", PICKER)
    assert answer["tote"] == "C01K"
    assert answer["message"] == (
        f"Switched to {b_pick.code}. Destination Loc: C01K. {a_pick.code} is still open.")


def test_switch_to_an_order_with_no_tote_leaves_the_instruction_to_the_heading(alloc, inv):
    a_pick, _ = _two_orders(alloc, inv)
    c_pick = pick_for(supply_order(alloc, alloc.beta, [(inv.pens, 2)]))
    answer = pick_scan(c_pick.code, a_pick.code, "C01J", PICKER)
    assert answer["tote"] is None
    assert answer["message"] == f"Switched to {c_pick.code}. {a_pick.code} is still open."


def test_switch_from_an_untouched_order_does_not_name_it(alloc, inv):
    _, a_pick, _ = _open(alloc, inv, [(inv.pens, 40)])
    b_pick = pick_for(supply_order(alloc, alloc.beta, [(inv.pens, 5)]))
    answer = pick_scan(b_pick.code, a_pick.code, None, PICKER)
    assert answer["message"] == "Order open."


def test_reopening_an_order_with_one_tote_makes_it_active(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    _active(pick, tote)
    answer = pick_scan(pick.code, None, None, PICKER)
    assert answer["tote"] == "C01J"
    assert answer["message"] == "Order open. Destination Loc: C01J."


def test_reopening_an_order_with_two_totes_asks_for_one(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    _active(pick, tote)
    make_container(inv, "C01K", kind="BIN")
    pick_scan("C01K", pick.code, "C01J", PICKER)
    answer = pick_scan(pick.code, None, None, PICKER)
    assert answer["tote"] is None and answer["message"] == "Order open."


def test_refusals_say_what_to_do(alloc, inv):
    inv.pens.label_code = "Q0PN"
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    with pytest.raises(InventoryError,
                       match=re.escape(f"{pick.code} is open. Scan a tote for it.")):
        pick_scan("Q0PN", pick.code, None, PICKER)
    code = _active(pick, tote)
    make_asset(alloc.tv, "A009")
    with pytest.raises(InventoryError, match=r"^Not on this order\. Put it back\.$"):
        pick_scan("A009", pick.code, code, PICKER)


def test_unknown_digits_get_the_maker_barcode_message(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="That's the maker's barcode. Scan the Q label."):
        pick_scan("012345678905", pick.code, code, PICKER)


def test_a_upc_without_its_check_digit_gets_the_maker_barcode_message(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    for scanned in ("01234567890", "9638507"):
        with pytest.raises(InventoryError, match="That's the maker's barcode. Scan the Q label."):
            pick_scan(scanned, pick.code, code, PICKER)


def test_unknown_letters_keep_the_unknown_message(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="Not an order, tote, item or asset tag."):
        pick_scan("ZZZ-NOPE", pick.code, code, PICKER)


def test_messages_say_into_and_picked(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40), (alloc.tv, 1)])
    code = _active(pick, tote)
    counted = pick_counted(pick.code, code, _lines(order)[0].id, 2, PICKER)
    assert counted["message"] == "2 Blue Pen into C01J. 2 of 40 picked."
    make_allocation(make_asset(alloc.tv, "A009"), _lines(order)[1])
    asset = pick_scan("A009", pick.code, code, PICKER)
    words = asset["order"]["lines"][1]["words"]
    assert asset["message"] == f"{words} A009 into C01J. 1 of 1 picked."


def test_tote_from_an_earlier_event_is_free(alloc, inv):
    _, old_pick, tote = _open(alloc, inv, [(inv.pens, 4)], event=alloc.other_event)
    _active(old_pick, tote)
    new_pick = pick_for(supply_order(alloc, alloc.alpha, [(inv.pens, 40)]))
    assert pick_scan("C01J", new_pick.code, None, PICKER)["tote"] == "C01J"
    assert InvPickTote.query.count() == 2


def test_item_before_tote_says_scan_a_tote_first(alloc, inv):
    inv.pens.label_code = "Q0PN"
    _, pick, _ = _open(alloc, inv, [(inv.pens, 40)])
    with pytest.raises(InventoryError, match="Scan an order or tote first"):
        pick_scan("Q0PN", None, None, PICKER)
    with pytest.raises(InventoryError,
                       match=re.escape(f"{pick.code} is open. Scan a tote for it.")):
        pick_scan("Q0PN", pick.code, None, PICKER)


def test_counted_prompt_offers_remaining(alloc, inv):
    inv.pens.label_code = "Q0PN"
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    line_id = _lines(order)[0].id
    answer = pick_scan("Q0PN", pick.code, code, PICKER)
    assert answer["prompt"] == {"work_line_id": line_id, "item": "Blue Pen",
                                "needed": 40, "picked": 0, "remaining": 40, "start": None}
    pick_counted(pick.code, code, line_id, 15, PICKER)
    assert pick_scan("Q0PN", pick.code, code, PICKER)["prompt"]["remaining"] == 25


def test_counted_prompt_prefills_only_small_counts(alloc, inv):
    inv.pens.label_code = "Q0PN"
    order, pick, tote = _open(alloc, inv, [(inv.pens, 19)])
    code = _active(pick, tote)
    line_id = _lines(order)[0].id
    pick_counted(pick.code, code, line_id, 3, PICKER)
    assert pick_scan("Q0PN", pick.code, code, PICKER)["prompt"]["start"] is None
    pick_counted(pick.code, code, line_id, 11, PICKER)
    assert pick_scan("Q0PN", pick.code, code, PICKER)["prompt"]["start"] == 5
    pick_counted(pick.code, code, line_id, 2, PICKER)
    assert pick_scan("Q0PN", pick.code, code, PICKER)["prompt"]["start"] == 3


def test_counted_over_remaining_is_refused(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    line_id = _lines(order)[0].id
    pick_counted(pick.code, code, line_id, 30, PICKER)
    with pytest.raises(InventoryError,
                       match=r"^Only 10 more needed\. Take the extras out\.$"):
        pick_counted(pick.code, code, line_id, 11, PICKER)
    with pytest.raises(InventoryError, match="whole number"):
        pick_counted(pick.code, code, line_id, 0, PICKER)
    answer = pick_counted(pick.code, code, line_id, 10, PICKER)
    assert answer["order"]["lines"][0]["picked"] == 40
    assert InvPickEntry.query.count() == 2


def test_full_line_refuses_a_second_scan(alloc, inv):
    inv.pens.label_code = "Q0PN"
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    pick_counted(pick.code, code, _lines(order)[0].id, 40, PICKER)
    with pytest.raises(InventoryError, match=r"^All 40 Blue Pen are picked\. Put this one back\.$"):
        pick_scan("Q0PN", pick.code, code, PICKER)


def test_full_single_line_says_already_picked(alloc, inv):
    inv.pens.label_code = "Q0PN"
    order, pick, tote = _open(alloc, inv, [(inv.pens, 1)])
    code = _active(pick, tote)
    pick_counted(pick.code, code, _lines(order)[0].id, 1, PICKER)
    with pytest.raises(InventoryError,
                       match=r"^Blue Pen is already picked\. Put this one back\.$"):
        pick_scan("Q0PN", pick.code, code, PICKER)


def test_reserved_line_takes_only_its_assets(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(alloc.tv, 1)])
    reserved = make_asset(alloc.tv, "A001")
    other = make_asset(alloc.tv, "A002")
    make_allocation(reserved, _lines(order)[0])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="Not this one: take A001"):
        pick_scan("A002", pick.code, code, PICKER)
    answer = pick_scan("A001", pick.code, code, PICKER)
    assert answer["order"]["lines"][0]["picked"] == 1
    entry = InvPickEntry.query.one()
    assert entry.unit_id == reserved.id and entry.allocation_created is False
    assert current_allocation(other.id) is None


def test_unreserved_pick_creates_a_reservation(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(inv.laptop, 2)])
    laptop = make_asset(inv.laptop, "A001")
    code = _active(pick, tote)
    pick_scan("A001", pick.code, code, PICKER)
    row = current_allocation(laptop.id)
    assert row is not None and row.work_line_id == _lines(order)[0].id
    assert InvPickEntry.query.one().allocation_created is True


def test_leads_reserve_item_waits_for_a_lead(alloc, inv):
    # The TV is marked leads reserve: 1 reserved fills its slot, the other slot waits.
    order, pick, tote = _open(alloc, inv, [(alloc.tv, 2)])
    reserved = make_asset(alloc.tv, "A001")
    make_asset(alloc.tv, "A002")
    make_allocation(reserved, _lines(order)[0])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="Ask a lead to reserve these first"):
        pick_scan("A002", pick.code, code, PICKER)
    pick_scan("A001", pick.code, code, PICKER)
    assert InvAllocation.query.count() == 1


def test_asset_on_another_pick_is_refused(alloc, inv):
    first, pick, tote = _open(alloc, inv, [(inv.laptop, 1)])
    make_asset(inv.laptop, "A001")
    code = _active(pick, tote)
    pick_scan("A001", pick.code, code, PICKER)
    with pytest.raises(InventoryError, match=f"{first.public_id} in C01J"):
        pick_scan("A001", pick.code, code, PICKER)
    second = pick_for(supply_order(alloc, alloc.beta, [(inv.laptop, 1)]))
    other_tote = make_container(inv, "C01K", kind="BIN")
    pick_scan("C01K", second.code, None, PICKER)
    with pytest.raises(InventoryError, match=f"{first.public_id} in C01J"):
        pick_scan("A001", second.code, other_tote.label_code, PICKER)
    assert InvPickEntry.query.count() == 1


def test_failed_check_is_refused_unchecked_is_accepted(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.laptop, 3)])
    failed = make_asset(inv.laptop, "A001")
    make_asset(inv.laptop, "A002")
    repair = make_asset(inv.laptop, "A003", condition=INV_CONDITION_REPAIR)
    db.session.add(InvPrepStatus(unit_id=failed.id, event_cycle_id=alloc.event.id,
                                 status=INV_PREP_FAILED_CHECK))
    db.session.flush()
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="Failed its check"):
        pick_scan("A001", pick.code, code, PICKER)
    with pytest.raises(InventoryError, match="is in repair"):
        pick_scan(repair.identifiers[0].value, pick.code, code, PICKER)
    assert pick_scan("A002", pick.code, code, PICKER)["order"]["lines"][0]["picked"] == 1
    # A later passing check clears the failure.
    db.session.add(InvPrepStatus(unit_id=failed.id, event_cycle_id=alloc.event.id,
                                 status=INV_PREP_CHECKED))
    db.session.flush()
    assert pick_scan("A001", pick.code, code, PICKER)["order"]["lines"][0]["picked"] == 2


def test_picked_asset_moves_into_the_tote(alloc, inv):
    _, pick, tote = _open(alloc, inv, [(inv.laptop, 1)])
    shelf = make_container(inv, "C001", kind="LOCATION")
    laptop = make_asset(inv.laptop, "A001")
    laptop.current_container_id = shelf.id
    db.session.flush()
    code = _active(pick, tote)
    answer = pick_scan("A001", pick.code, code, PICKER)
    assert answer["message"] == "Laptop A001 into C01J. 1 of 1 picked."
    assert laptop.current_container_id == tote.id
    assert InvPickEntry.query.one().from_container_id == shelf.id
    move = InvMovement.query.filter_by(unit_id=laptop.id).order_by(InvMovement.id.desc()).first()
    assert (move.from_container_id, move.to_container_id) == (shelf.id, tote.id)


def test_reopened_order_is_refused_and_entries_stay(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    line_id = _lines(order)[0].id
    pick_counted(pick.code, code, line_id, 5, PICKER)
    order.status = "SUBMITTED"
    db.session.flush()
    for scan in (lambda: pick_scan(order.public_id, None, None, PICKER),
                 lambda: pick_scan("C01J", None, None, PICKER),
                 lambda: pick_counted(pick.code, code, line_id, 5, PICKER)):
        with pytest.raises(InventoryError, match=REOPENED):
            scan()
    order.status = "FINALIZED"
    db.session.get(SupplyOrderDetail, order.id).closed_at = db.func.now()
    db.session.flush()
    with pytest.raises(InventoryError, match=REOPENED):
        pick_scan(order.public_id, None, None, PICKER)
    assert InvPickEntry.query.count() == 1


def test_stock_counts_never_change(alloc, inv):
    shelf = make_container(inv, "C001", kind="LOCATION")
    add_stock(inv.pens, shelf, 100, PICKER)
    order, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    moves_before = InvMovement.query.count()
    pick_counted(pick.code, code, _lines(order)[0].id, 40, PICKER)
    assert stock_quantity(inv.pens, shelf) == 100
    assert stock_quantity(inv.pens, tote) == 0
    assert InvMovement.query.count() == moves_before
    assert InvPickEntry.query.one().from_container_id is None


def test_payload_counts_untagged_units(alloc, inv):
    from app.inventory.ledger import add_unit
    order, pick, _ = _open(alloc, inv, [(alloc.tv, 1)])
    unit = add_unit(alloc.tv, None, Actor(user_id="test:invadmin"), [], name="Spare TV")
    make_allocation(unit, _lines(order)[0])
    line = order_payload(pick)["lines"][0]
    assert (line["take"], line["untagged"]) == ([], 1)


def test_order_payload_lists_reserved_codes_still_to_take(alloc, inv):
    order, pick, tote = _open(alloc, inv, [(alloc.tv, 2)])
    first = make_asset(alloc.tv, "A001")
    second = make_asset(alloc.tv, "A002")
    make_allocation(first, _lines(order)[0])
    make_allocation(second, _lines(order)[0])
    code = _active(pick, tote)
    pick_scan("A001", pick.code, code, PICKER)
    assert order_payload(pick)["lines"][0]["take"] == ["A002"]


def test_pick_refuses_the_maker_barcode_when_a_q_code_exists(alloc, inv):
    inv.pens.barcode = "PEN-123"
    inv.pens.label_code = "Q0PN"
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="That's the maker's barcode. Scan the Q label."):
        pick_scan("PEN-123", pick.code, code, PICKER)
    assert pick_scan("q-0pn", pick.code, code, PICKER)["prompt"]["remaining"] == 40


def test_a_maker_barcode_on_an_item_with_no_q_code_is_refused_too(alloc, inv):
    inv.pens.barcode = "PEN-123"
    _, pick, tote = _open(alloc, inv, [(inv.pens, 40)])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="That's the maker's barcode. Scan the Q label."):
        pick_scan("PEN-123", pick.code, code, PICKER)


def test_pick_takes_the_matching_asset_the_order_asks_for(alloc, inv):
    """Two vendors can put the same bare number on their tags."""
    from app.inventory.rentals import add_line, create_order, receive_rental
    ids = {}
    for vendor, item in (("Vendor A", inv.laptop), ("Vendor B", inv.wap)):
        order = create_order(alloc.event.id, vendor, None, None, "test:invadmin")
        line = add_line(order, item, None, 5, "TAG")
        ids[vendor] = receive_rental(line.id, PICKER, tag="0001234")["unit_id"]
    _, pick, tote = _open(alloc, inv, [(inv.laptop, 2)])
    code = _active(pick, tote)
    pick_scan("0001234", pick.code, code, PICKER)
    assert InvPickEntry.query.one().unit_id == ids["Vendor A"]


@pytest.mark.parametrize("items", [("laptop", "wap"), ("pens",)])
def test_pick_refuses_a_shared_number_it_cannot_settle(alloc, inv, items):
    from app.inventory.rentals import add_line, create_order, receive_rental
    for vendor, item in (("Vendor A", inv.laptop), ("Vendor B", inv.wap)):
        order = create_order(alloc.event.id, vendor, None, None, "test:invadmin")
        receive_rental(add_line(order, item, None, 5, "TAG").id, PICKER, tag="0001234")
    _, pick, tote = _open(alloc, inv, [(getattr(inv, name), 2) for name in items])
    code = _active(pick, tote)
    with pytest.raises(InventoryError, match="Two assets match"):
        pick_scan("0001234", pick.code, code, PICKER)
    assert InvPickEntry.query.count() == 0
