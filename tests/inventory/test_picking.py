"""Pick lines and order states, read live from the order."""
from datetime import datetime, timedelta

import pytest

from app import db
from app.inventory.ledger import InventoryError
from app.inventory.picking import (
    LINE_ASSET, LINE_AT_PICKUP, LINE_COUNTED, LINE_PLACEHOLDER, PICK_COMPLETE, PICK_NEEDS_TAGGING, PICK_IN_PROGRESS, PICK_LABEL,
    PICK_NONE, PICK_PARTIAL, mark_written, order_lines, pick_for, pick_state, pickable_order,
    pickup_rank,
)
from app.models import InvPickEntry, InvPickTote, SupplyCategory, SupplyItem, SupplyOrderDetail
from tests.inventory.helpers import make_allocation, make_asset, make_container, supply_order

T0 = datetime(2027, 2, 1, 12, 0)


def _line_for(order, item):
    return next(line for line in order.lines if line.supply_detail.item_id == item.id)


def _tote(inv, pick, code="C-0050"):
    tote = InvPickTote(pick_id=pick.id, container_id=make_container(inv, code, kind="BIN").id,
                       event_cycle_id=pick.event_cycle_id)
    db.session.add(tote)
    db.session.flush()
    return tote


def _entry(pick, tote, line, quantity, at=T0):
    db.session.add(InvPickEntry(pick_id=pick.id, tote_id=tote.id, work_line_id=line.id,
                                item_id=line.supply_detail.item_id, quantity=quantity))
    pick.last_write_at = at
    db.session.flush()


def _state(order, pick):
    return pick_state(pick, order_lines(order, pick))


def test_lines_skip_removed_and_zero_approved(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40), (alloc.tv, 2), (inv.laptop, 0)])
    _line_for(order, alloc.tv).supply_detail.removed_at = T0
    db.session.flush()
    lines = order_lines(order, None)
    assert [(line.item.id, line.needed, line.picked) for line in lines] == [(inv.pens.id, 40, 0)]
    assert lines[0].words == "Blue Pen"


def test_line_kinds_and_at_pickup_is_never_short(alloc, inv):
    inv.pens.pick_at_pickup = True
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40), (alloc.tv, 2)])
    kinds = {line.item.id: (line.kind, line.short) for line in order_lines(order, None)}
    assert kinds == {inv.pens.id: (LINE_AT_PICKUP, 0), alloc.tv.id: (LINE_ASSET, 2)}
    inv.pens.pick_at_pickup = False
    assert order_lines(order, None)[0].kind == LINE_COUNTED


def test_lines_sort_by_category_then_line_number(alloc, inv):
    paper = SupplyCategory(code="PAPER", name="Paper", is_active=True, sort_order=2)
    cleaning = SupplyCategory(code="CLEANING", name="Cleaning", is_active=True, sort_order=1)
    db.session.add_all([paper, cleaning])
    db.session.flush()
    copy_paper = SupplyItem(category_id=paper.id, item_name="Copy Paper", unit="ream")
    wipes = SupplyItem(category_id=cleaning.id, item_name="Wipes", unit="tub")
    db.session.add_all([copy_paper, wipes])
    db.session.flush()
    order = supply_order(alloc, alloc.alpha, [(copy_paper, 2), (wipes, 3), (inv.pens, 40)])
    lines = order_lines(order, None)
    assert [line.words for line in lines] == ["Wipes", "Copy Paper", "Blue Pen"]
    assert [line.category for line in lines] == ["Cleaning", "Paper", "General"]


def test_placeholder_line_is_never_short(alloc, inv):
    alloc.tv.is_placeholder = True
    alloc.tv.pick_at_pickup = True
    order = supply_order(alloc, alloc.alpha, [(alloc.tv, 3), (inv.pens, 40)])
    pick = pick_for(order)
    _entry(pick, _tote(inv, pick), _line_for(order, inv.pens), 40)
    pick.finished_at = T0 + timedelta(seconds=1)
    lines = order_lines(order, pick)
    placeholder = next(line for line in lines if line.item.id == alloc.tv.id)
    assert (placeholder.kind, placeholder.short) == (LINE_PLACEHOLDER, 0)
    assert pick_state(pick, lines) == PICK_COMPLETE


def test_placeholder_with_entries_is_never_short(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    _entry(pick, _tote(inv, pick), _line_for(order, inv.pens), 1)
    inv.pens.is_placeholder = True
    line = order_lines(order, pick)[0]
    assert (line.kind, line.picked, line.short) == (LINE_PLACEHOLDER, 1, 0)


def test_reserved_units_ride_on_their_line(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(alloc.tv, 2)])
    unit = make_asset(alloc.tv, "U-0001")
    make_allocation(unit, _line_for(order, alloc.tv))
    assert order_lines(order, None)[0].reserved == (unit,)


def _untagged(item):
    from app.inventory.ledger import Actor, add_unit
    unit = add_unit(item, None, Actor(user_id="test:invadmin"), [], name="Spare unit")
    unit.condition = "IN_SERVICE"
    db.session.flush()
    return unit


def test_untagged_reservation_reads_needs_tagging(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(alloc.tv, 1)])
    make_allocation(_untagged(alloc.tv), _line_for(order, alloc.tv))
    pick = pick_for(order)
    _tote(inv, pick)
    pick.finished_at = datetime.utcnow() + timedelta(seconds=1)
    lines = order_lines(order, pick)
    assert lines[0].untagged == 1
    assert pick_state(pick, lines) == PICK_NEEDS_TAGGING


def test_tagged_shortfall_still_reads_partial(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(alloc.tv, 2)])
    make_allocation(_untagged(alloc.tv), _line_for(order, alloc.tv))
    pick = pick_for(order)
    _tote(inv, pick)
    pick.finished_at = datetime.utcnow() + timedelta(seconds=1)
    assert pick_state(pick, order_lines(order, pick)) == PICK_PARTIAL


def test_state_moves_label_to_in_progress_to_partial_to_complete(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    assert _state(order, None) == PICK_NONE
    pick = pick_for(order)
    assert _state(order, pick) == PICK_LABEL
    tote = _tote(inv, pick)
    assert _state(order, pick) == PICK_IN_PROGRESS
    line = _line_for(order, inv.pens)
    _entry(pick, tote, line, 30)
    pick.finished_at = T0 + timedelta(seconds=1)
    assert _state(order, pick) == PICK_PARTIAL
    _entry(pick, tote, line, 10, at=T0 + timedelta(seconds=2))
    assert _state(order, pick) == PICK_IN_PROGRESS
    pick.finished_at = T0 + timedelta(seconds=3)
    assert _state(order, pick) == PICK_COMPLETE


def test_a_raised_line_after_finish_reads_partial(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    line = _line_for(order, inv.pens)
    _entry(pick, _tote(inv, pick), line, 40)
    pick.finished_at = T0 + timedelta(seconds=1)
    assert _state(order, pick) == PICK_COMPLETE
    line.supply_detail.quantity_approved = 50
    db.session.flush()
    assert _state(order, pick) == PICK_PARTIAL


def test_mark_written_after_finish_reads_in_progress(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    _tote(inv, pick)
    pick.finished_at = datetime.utcnow() - timedelta(minutes=1)
    mark_written(pick)
    assert _state(order, pick) == PICK_IN_PROGRESS


def test_pick_for_returns_the_same_pick(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    assert pick_for(order) is pick
    assert (pick.code, pick.event_cycle_id, pick.department_id) == (
        "TST27-ALPHA-SUP-1", alloc.event.id, alloc.alpha.id)


def test_pickable_order_finds_by_public_id_in_any_case(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    assert pickable_order(" tst27-alpha-sup-1 ") is order
    assert pickable_order("TST27-ALPHA-SUP-9") is None


@pytest.mark.parametrize("status,closed", [("SUBMITTED", False), ("FINALIZED", True)])
def test_unfinalized_or_closed_order_is_refused_with_reopened(alloc, inv, status, closed):
    supply_order(alloc, alloc.alpha, [(inv.pens, 40)], status=status)
    if closed:
        SupplyOrderDetail.query.one().closed_at = T0
    db.session.flush()
    with pytest.raises(InventoryError, match="This order was reopened. Ask a Supply admin."):
        pickable_order("TST27-ALPHA-SUP-1")


def test_pickup_rank_orders_by_options_with_other_last():
    tuesday, wednesday = "Tuesday Evening (after 6 PM)", "Wednesday Mid-day (after 12:01 PM)"
    other = "Other, Please Add Preferred Date / Time to Order Notes"
    ranked = sorted([other, None, wednesday, "Friday", tuesday], key=pickup_rank)
    assert ranked[:2] == [tuesday, wednesday]
    assert set(ranked[2:]) == {other, None, "Friday"}


def test_finish_with_nothing_picked_reads_partial(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    pick.finished_at = T0
    assert _state(order, pick) == PICK_PARTIAL
