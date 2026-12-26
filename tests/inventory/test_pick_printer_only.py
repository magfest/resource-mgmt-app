"""Printer-only picks: a department's TechOps printers with no main Supply order to ride on."""
import pytest

from app import db
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_labels import print_printer_only
from app.inventory.pick_scan import pick_scan
from app.inventory.pick_zpl import render_kickoff
from app.inventory.picking import order_lines, printer_only_rows
from app.models import InvPick, InvPrintJob, SupplyOrderDetail
from tests.inventory.helpers import (
    login, make_allocation, make_asset, make_container, supply_order, techops_line,
)
from tests.inventory.test_deployment_report import make_room

PICKER = Actor(user_id="test:operator")


def _printer(alloc, dept, code="R301"):
    room = make_room(f"Room {code[1:]}", code, dept=dept, event=alloc.event)
    return techops_line(alloc, dept, line_status="APPROVED", space=room)


def _listed(alloc):
    return [(row.department.code, row.printers) for row in printer_only_rows(alloc.event)]


def test_listed_only_without_a_finalized_open_main_order(alloc, inv):
    _printer(alloc, alloc.alpha)
    _printer(alloc, alloc.beta, "R302")
    main = supply_order(alloc, alloc.beta, [(inv.pens, 4)])
    supply_order(alloc, alloc.alpha, [(inv.pens, 2)], kind="SUPPLEMENTARY")
    assert _listed(alloc) == [("ALPHA", 1)]
    db.session.get(SupplyOrderDetail, main.id).closed_at = db.func.now()
    db.session.flush()
    assert _listed(alloc) == [("ALPHA", 1), ("BETA", 1)]


def test_printer_only_code_opens_the_pick(alloc, inv, sheet_route):
    line = _printer(alloc, alloc.alpha)
    job = print_printer_only(alloc.event, alloc.alpha, PICKER, "printers-1")
    assert job.code == "TST27-ALPHA-PRINTERS"
    assert job.fields["printers_only"] is True and job.fields["printer_count"] == 1
    assert "Printers only" in render_kickoff(job.code, job.fields, 203)
    answer = pick_scan("tst27-alpha-printers", None, None, PICKER)
    assert answer["order"]["public_id"] == "TST27-ALPHA-PRINTERS"
    assert [(ln["words"], ln["needed"]) for ln in answer["order"]["lines"]] == [
        ("Printer · Room 301", 1)]
    assert InvPick.query.filter_by(code=job.code).one().work_item_id is None
    assert line.id


def test_printers_stay_on_a_started_printer_only_pick(alloc, inv, sheet_route):
    line = _printer(alloc, alloc.alpha)
    make_allocation(make_asset(alloc.printer, "U-00001"), line)
    print_printer_only(alloc.event, alloc.alpha, PICKER, "printers-1")
    make_container(inv, "C-0050", kind="BIN")
    pick_scan("TST27-ALPHA-PRINTERS", None, None, PICKER)
    pick_scan("C-0050", "TST27-ALPHA-PRINTERS", None, PICKER)
    main = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    assert [ln.words for ln in order_lines(main, None)] == ["Blue Pen"]
    assert _listed(alloc) == [("ALPHA", 1)]
    answer = pick_scan("U-00001", "TST27-ALPHA-PRINTERS", "C-0050", PICKER)
    assert answer["order"]["lines"][0]["picked"] == 1


def test_an_unstarted_printer_only_pick_gives_way_to_the_main_order(alloc, inv, sheet_route):
    _printer(alloc, alloc.alpha)
    print_printer_only(alloc.event, alloc.alpha, PICKER, "printers-1")
    main = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    assert _listed(alloc) == []
    assert [ln.words for ln in order_lines(main, None)] == ["Blue Pen", "Printer · Room 301"]
    with pytest.raises(InventoryError, match=f"These printers ride on {main.public_id} now"):
        pick_scan("TST27-ALPHA-PRINTERS", None, None, PICKER)


def test_printer_only_label_refused_with_an_open_main_order(alloc, inv, sheet_route):
    _printer(alloc, alloc.alpha)
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    with pytest.raises(InventoryError, match="ride on"):
        print_printer_only(alloc.event, alloc.alpha, PICKER, "printers-1")


def test_operator_prints_from_the_picking_page(client, alloc, inv, sheet_route):
    _printer(alloc, alloc.alpha)
    db.session.commit()
    login(client, "test:operator")
    page = client.get(f"/inv/picking?event={alloc.event.id}").get_data(as_text=True)
    assert "Printers with no order to ride on" in page and "Alpha Team" in page
    response = client.post(f"/inv/picking/printers/{alloc.alpha.id}/print",
                           data={"event_id": alloc.event.id, "page_token": "abc123"})
    assert response.status_code == 302
    assert InvPrintJob.query.filter_by(code="TST27-ALPHA-PRINTERS").count() == 1
    client.post(f"/inv/picking/printers/{alloc.alpha.id}/print",
                data={"event_id": alloc.event.id, "page_token": "abc123"})
    assert InvPrintJob.query.filter_by(code="TST27-ALPHA-PRINTERS").count() == 1


@pytest.mark.parametrize("status", ["SUBMITTED", "AWAITING_DISPATCH", "NEEDS_INFO"])
def test_department_with_submitted_order_is_not_listed(alloc, inv, status):
    _printer(alloc, alloc.alpha)
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)], status=status)
    assert _listed(alloc) == []


def test_department_with_reopened_order_is_not_listed(alloc, inv):
    _printer(alloc, alloc.alpha)
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    order.status = "SUBMITTED"
    db.session.flush()
    assert _listed(alloc) == []


def test_department_with_draft_order_is_listed(alloc, inv):
    _printer(alloc, alloc.alpha)
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)], status="DRAFT")
    assert _listed(alloc) == [("ALPHA", 1)]


def test_started_printer_pick_stays_listed(alloc, inv, sheet_route):
    _printer(alloc, alloc.alpha)
    print_printer_only(alloc.event, alloc.alpha, PICKER, "printers-1")
    make_container(inv, "C-0050", kind="BIN")
    pick_scan("TST27-ALPHA-PRINTERS", None, None, PICKER)
    pick_scan("C-0050", "TST27-ALPHA-PRINTERS", None, PICKER)
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)], status="SUBMITTED")
    assert _listed(alloc) == [("ALPHA", 1)]
