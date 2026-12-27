"""TechOps printers on a department's main Supply order: lines, picking, and tote labels."""
import pytest

from app import db
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_labels import finish_pick, kickoff_fields, tote_fields
from app.inventory.pick_scan import pick_counted, pick_scan
from app.inventory.picking import (
    LINE_ASSET, PICK_COMPLETE, PICK_PARTIAL, order_lines, pick_for, pick_state,
)
from app.models import InvPickTote, InvPrintJob, TechOpsLineDetail
from tests.inventory.helpers import (
    make_allocation, make_asset, make_container, supply_order, techops_line,
)
from tests.inventory.test_deployment_report import make_room

PICKER = Actor(user_id="test:operator")


def _printer(alloc, dept, room_name="Room 301", code="R301", status="APPROVED"):
    room = make_room(room_name, code, dept=dept, event=alloc.event)
    return techops_line(alloc, dept, line_status=status, status="SUBMITTED", space=room)


def test_printer_shows_on_main_order_only(alloc, inv):
    main = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    extra = supply_order(alloc, alloc.alpha, [(inv.pens, 5)], kind="SUPPLEMENTARY")
    approved = _printer(alloc, alloc.alpha)
    _printer(alloc, alloc.alpha, "Room 302", "R302", status="PENDING")
    _printer(alloc, alloc.beta, "Room 303", "R303")
    lines = order_lines(main, None)
    printers = [line for line in lines if line.service_type_id is not None]
    assert [(p.work_line_id, p.words, p.needed, p.kind, p.room) for p in printers] == [
        (approved.id, "Printer · Room 301", 1, LINE_ASSET, "Room 301")]
    assert lines[0].words == "Blue Pen", "Supply lines come first"
    assert all(line.service_type_id is None for line in order_lines(extra, None))
    assert kickoff_fields(main, lines)["printer_count"] == 1
    assert kickoff_fields(main, lines)["line_count"] == 1


def test_printer_approved_after_finish_turns_complete_to_partial(alloc, inv, sheet_route):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    pick_scan("C-0050", pick.code, None, PICKER)
    pick_counted(pick.code, "C-0050", order.lines[0].id, 4, PICKER)
    finish_pick(pick, PICKER)
    assert pick_state(pick, order_lines(order, pick)) == PICK_COMPLETE
    _printer(alloc, alloc.alpha)
    assert pick_state(pick, order_lines(order, pick)) == PICK_PARTIAL


def test_reserved_printer_is_picked_and_an_unreserved_one_waits(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    line = _printer(alloc, alloc.alpha)
    reserved = make_asset(alloc.printer, "U-00001")
    make_asset(alloc.printer, "U-00002")
    make_allocation(reserved, line)
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    pick_scan("C-0050", pick.code, None, PICKER)
    with pytest.raises(InventoryError, match="Not this one: take U-00001"):
        pick_scan("U-00002", pick.code, "C-0050", PICKER)
    answer = pick_scan("U-00001", pick.code, "C-0050", PICKER)
    assert answer["order"]["lines"][1] == {
        "words": "Printer · Room 301", "needed": 1, "picked": 1, "kind": LINE_ASSET,
        "take": [], "untagged": 0, "techops": True, "category": None}


def test_an_unreserved_printer_line_asks_for_a_lead(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    _printer(alloc, alloc.alpha)
    make_asset(alloc.printer, "U-00002")
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    pick_scan("C-0050", pick.code, None, PICKER)
    with pytest.raises(InventoryError, match="Ask a lead to reserve these first"):
        pick_scan("U-00002", pick.code, "C-0050", PICKER)


def test_room_change_reprints_one_tote(alloc, inv, sheet_route):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    line = _printer(alloc, alloc.alpha)
    printer = make_asset(alloc.printer, "U-00001")
    make_allocation(printer, line)
    pick = pick_for(order)
    for code in ("C-0050", "C-0051"):
        make_container(inv, code, kind="BIN")
    pick_scan("C-0050", pick.code, None, PICKER)
    pick_scan("U-00001", pick.code, "C-0050", PICKER)
    pick_scan("C-0051", pick.code, None, PICKER)
    pick_counted(pick.code, "C-0051", order.lines[0].id, 4, PICKER)
    assert finish_pick(pick, PICKER)["labels"] == 2
    first = InvPickTote.query.filter_by(container_id=printer.current_container_id).one()
    assert tote_fields(pick, first)["printer_rooms"] == ["Room 301"]
    moved = make_room("Room 410", "R410", dept=alloc.alpha, event=alloc.event)
    db.session.get(TechOpsLineDetail, line.id).space_id = moved.id
    db.session.flush()
    assert finish_pick(pick, PICKER)["labels"] == 1
    newest = InvPrintJob.query.order_by(InvPrintJob.id.desc()).first()
    assert newest.code == "C-0050" and newest.fields["printer_rooms"] == ["Room 410"]
