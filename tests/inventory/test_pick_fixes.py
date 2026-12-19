"""Fixing a pick from the Picking page: each fix changes the pick and writes a history row."""
import pytest

from app import db
from app.inventory.allocation import current_allocation
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_fixes import (
    move_entry, pick_history, reduce_entry, remove_entry, remove_tote, reprint_tote,
)
from app.inventory.pick_scan import pick_counted, pick_scan
from app.inventory.picking import PICK_PARTIAL, order_lines, pick_for, pick_state
from app.models import InvPickEntry, InvPickTote, InvPrintJob
from tests.inventory.helpers import login, make_asset, make_container, supply_order

PICKER = Actor(user_id="test:operator")
FIXER = Actor(user_id="test:admin")


def _picked(alloc, inv, lines, totes=("C-0050",)):
    order = supply_order(alloc, alloc.alpha, lines)
    pick = pick_for(order)
    for code in totes:
        make_container(inv, code, kind="BIN")
    pick_scan(totes[0], pick.code, None, PICKER)
    return order, pick


def _history(pick):
    return [(row.action, row.summary, row.performed_by_user_id) for row in pick_history(pick)]


def test_reduce_a_counted_entry(alloc, inv, sheet_route):
    from app.inventory.pick_labels import finish_pick
    order, pick = _picked(alloc, inv, [(inv.pens, 10)])
    pick_counted(pick.code, "C-0050", order.lines[0].id, 10, PICKER)
    finish_pick(pick, PICKER)
    entry = InvPickEntry.query.one()
    assert reduce_entry(entry.id, 6, FIXER) == "Blue Pen in C-0050: 10 → 6."
    assert entry.quantity == 6
    assert pick_state(pick, order_lines(order, pick)) == PICK_PARTIAL
    with pytest.raises(InventoryError, match="Enter a number from 1 to 5"):
        reduce_entry(entry.id, 6, FIXER)
    row = pick_history(pick)[0]
    assert (row.action, row.performed_by_user_id) == ("REDUCE", "test:admin")
    assert row.created_at is not None


def test_remove_an_asset_entry_releases_a_reservation_picking_made(alloc, inv):
    _, pick = _picked(alloc, inv, [(inv.laptop, 1)])
    laptop = make_asset(inv.laptop, "U-00001")
    pick_scan("U-00001", pick.code, "C-0050", PICKER)
    entry = InvPickEntry.query.one()
    tote_id = laptop.current_container_id
    assert remove_entry(entry.id, FIXER) == "Removed U-00001 from C-0050. Its location is unchanged."
    assert InvPickEntry.query.count() == 0
    assert current_allocation(laptop.id) is None
    assert laptop.current_container_id == tote_id
    assert _history(pick) == [("REMOVE_ENTRY", "Removed U-00001 from C-0050.", "test:admin")]


def test_move_an_entry_to_another_tote(alloc, inv):
    order, pick = _picked(alloc, inv, [(inv.pens, 10), (inv.laptop, 1)], ("C-0050", "C-0051"))
    laptop = make_asset(inv.laptop, "U-00001")
    pick_counted(pick.code, "C-0050", order.lines[0].id, 4, PICKER)
    pick_scan("U-00001", pick.code, "C-0050", PICKER)
    pick_scan("C-0051", pick.code, None, PICKER)
    other = InvPickTote.query.filter(InvPickTote.pick_id == pick.id).order_by(
        InvPickTote.id.desc()).first()
    counted, asset = InvPickEntry.query.order_by(InvPickEntry.id).all()
    assert move_entry(counted.id, other.id, FIXER) == "Moved 4 Blue Pen from C-0050 to C-0051."
    assert move_entry(asset.id, other.id, FIXER) == "Moved U-00001 from C-0050 to C-0051."
    assert counted.tote_id == other.id and asset.tote_id == other.id
    assert laptop.current_container_id == other.container_id
    assert [a for a, _, _ in _history(pick)] == ["MOVE_ENTRY", "MOVE_ENTRY"]
    stranger = supply_order(alloc, alloc.beta, [(inv.pens, 1)])
    make_container(inv, "C-0052", kind="BIN")
    pick_scan("C-0052", pick_for(stranger).code, None, PICKER)
    theirs = InvPickTote.query.order_by(InvPickTote.id.desc()).first()
    with pytest.raises(InventoryError, match="not on this order"):
        move_entry(counted.id, theirs.id, FIXER)


def test_remove_an_empty_tote(alloc, inv):
    order, pick = _picked(alloc, inv, [(inv.pens, 10)], ("C-0050", "C-0051"))
    pick_counted(pick.code, "C-0050", order.lines[0].id, 4, PICKER)
    pick_scan("C-0051", pick.code, None, PICKER)
    full, empty = InvPickTote.query.order_by(InvPickTote.id).all()
    with pytest.raises(InventoryError, match="C-0050 still holds picked items"):
        remove_tote(full.id, FIXER)
    assert remove_tote(empty.id, FIXER) == "Removed tote C-0051 from the order."
    assert InvPickTote.query.count() == 1
    other = pick_for(supply_order(alloc, alloc.beta, [(inv.pens, 1)]))
    assert pick_scan("C-0051", other.code, None, PICKER)["added"] is True
    assert _history(pick)[0][:2] == ("REMOVE_TOTE", "Removed tote C-0051 from the order.")


def test_reprint_a_tote_label(alloc, inv, sheet_route):
    _, pick = _picked(alloc, inv, [(inv.pens, 10)])
    tote = InvPickTote.query.one()
    assert reprint_tote(tote.id, FIXER, "fix-1") == "Label for C-0050 queued."
    reprint_tote(tote.id, FIXER, "fix-1")
    assert InvPrintJob.query.filter_by(code="C-0050").count() == 1
    assert tote.label_printed_at is not None
    assert _history(pick)[0][:2] == ("REPRINT_TOTE", "Reprinted the label for C-0050.")


def test_fix_page_is_for_inventory_operators(client, alloc, inv):
    order, pick = _picked(alloc, inv, [(inv.pens, 10)])
    pick_counted(pick.code, "C-0050", order.lines[0].id, 10, PICKER)
    db.session.commit()
    entry_id = InvPickEntry.query.one().id
    login(client, "test:supplyadmin")
    page = client.get(f"/inv/picking/pick/{pick.id}").get_data(as_text=True)
    assert "C-0050" in page and "Reduce" not in page
    assert client.post(f"/inv/picking/entry/{entry_id}/reduce",
                       data={"quantity": 3}).status_code == 403
    login(client, "test:operator")
    page = client.get(f"/inv/picking/pick/{pick.id}").get_data(as_text=True)
    assert "Reduce" in page
    response = client.post(f"/inv/picking/entry/{entry_id}/reduce", data={"quantity": 3})
    assert response.status_code == 302 and response.location.endswith(f"/inv/picking/pick/{pick.id}")
    assert db.session.get(InvPickEntry, entry_id).quantity == 3
    page = client.get(f"/inv/picking/pick/{pick.id}").get_data(as_text=True)
    assert "Blue Pen in C-0050: 10 → 3." in page and "test:operator" not in page
