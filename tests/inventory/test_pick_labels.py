"""Kickoff labels: bulk print, reprint, and the sideways 6x4 layout."""
import pytest

from app import db
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_labels import (
    PICK_NEEDS_SHEET, kickoff_count, kickoff_fields, print_kickoff_labels, reprint_kickoff,
)
from app.inventory.pick_zpl import render_kickoff
from app.inventory.picking import order_lines
from app.inventory.printing import render_job
from app.models import InvPick, InvPrinter, InvPrintJob, InvPrintRoute, SupplyOrderDetail
from app.models.constants import INV_JOB_PICK_ORDER
from tests.inventory.helpers import supply_order

ADMIN = Actor(user_id="test:supplyadmin")
TUESDAY = "Tuesday Evening (after 6 PM)"
WEDNESDAY = "Wednesday Mid-day (after 12:01 PM)"
FIELDS = {"event": "TST27", "department": "Alpha Team", "public_id": "TST27-ALPHA-SUP-1",
          "pickup": TUESDAY, "line_count": 2, "item_count": 42, "at_pickup_count": 1,
          "printer_count": 0}


def test_kickoff_zpl_holds_only_the_public_id_in_its_qr():
    zpl = render_kickoff("TST27-ALPHA-SUP-1", FIELDS, 203)
    assert zpl.count("^BQ") == 1 and "^FDQA,TST27-ALPHA-SUP-1^FS" in zpl
    assert "^PW812" in zpl and "^LL1218" in zpl and zpl.count("^XA") == 1


@pytest.mark.parametrize("code", ["http://TST27-ALPHA-SUP-1", "TST27 ALPHA", "TST27-ÄLPHA", ""])
def test_kickoff_refuses_a_code_the_scanner_would_not_type(code):
    with pytest.raises(ValueError):
        render_kickoff(code, FIELDS, 203)


def test_kickoff_shows_department_pickup_and_counts(alloc, inv):
    inv.laptop.pick_at_pickup = True
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40), (alloc.tv, 2), (inv.laptop, 3)],
                         pickup_time=TUESDAY)
    fields = kickoff_fields(order, order_lines(order, None))
    assert fields == FIELDS
    zpl = render_kickoff(order.public_id, fields, 300)
    for text in ("PICK THIS ORDER · TST27", "Alpha Team", "Pickup Tuesday Evening (after 6 PM)",
                 "2 lines · 42 items", "1 line at pickup"):
        assert text in zpl


def _orders(alloc, inv):
    alpha = supply_order(alloc, alloc.alpha, [(inv.pens, 40)], pickup_time=WEDNESDAY)
    beta = supply_order(alloc, alloc.beta, [(inv.pens, 5)], pickup_time=TUESDAY)
    supply_order(alloc, alloc.alpha, [(inv.pens, 1)], status="SUBMITTED", kind="SUPPLEMENTARY")
    closed = supply_order(alloc, alloc.beta, [(inv.pens, 1)], kind="SUPPLEMENTARY")
    db.session.get(SupplyOrderDetail, closed.id).closed_at = db.func.now()
    supply_order(alloc, alloc.alpha, [(inv.pens, 1)], event=alloc.other_event)
    db.session.flush()
    return alpha, beta


def test_bulk_print_skips_printed_unfinalized_closed_and_other_events(alloc, inv, sheet_route):
    _orders(alloc, inv)
    assert kickoff_count(alloc.event) == 2
    assert print_kickoff_labels(alloc.event, ADMIN) == 2
    jobs = InvPrintJob.query.all()
    assert {job.job_type for job in jobs} == {INV_JOB_PICK_ORDER}
    assert len({job.batch_id for job in jobs}) == 1
    assert all(pick.kickoff_printed_at for pick in InvPick.query.all())


def test_bulk_print_twice_queues_nothing_new(alloc, inv, sheet_route):
    _orders(alloc, inv)
    print_kickoff_labels(alloc.event, ADMIN)
    assert kickoff_count(alloc.event) == 0
    assert print_kickoff_labels(alloc.event, ADMIN) == 0
    assert InvPrintJob.query.count() == 2


def test_bulk_print_sorts_by_pickup_then_department(alloc, inv, sheet_route):
    alpha, beta = _orders(alloc, inv)
    print_kickoff_labels(alloc.event, ADMIN)
    assert [job.code for job in InvPrintJob.query.order_by(InvPrintJob.id)] == [
        beta.public_id, alpha.public_id]


def test_render_job_uses_the_kickoff_layout(alloc, inv, sheet_route):
    _orders(alloc, inv)
    print_kickoff_labels(alloc.event, ADMIN)
    zpl = render_job(InvPrintJob.query.first())
    assert "^BQ" in zpl and "^LH" not in zpl.replace("^LH0,0", "")


def test_reprint_queues_one_label_per_request(alloc, inv, sheet_route):
    alpha, _ = _orders(alloc, inv)
    print_kickoff_labels(alloc.event, ADMIN)
    first = reprint_kickoff(alpha, ADMIN, "reprint-1")
    assert reprint_kickoff(alpha, ADMIN, "reprint-1") is first
    assert InvPrintJob.query.count() == 3 and first.code == alpha.public_id


def test_a_route_to_a_small_printer_refuses_to_print(alloc, inv, sheet_route):
    _orders(alloc, inv)
    small = InvPrinter(name="Small", dpi=203, width_in=2, height_in=3, device_name="Small")
    db.session.add(small)
    db.session.flush()
    InvPrintRoute.query.filter_by(job_type=INV_JOB_PICK_ORDER).one().printer_id = small.id
    with pytest.raises(InventoryError, match=PICK_NEEDS_SHEET):
        print_kickoff_labels(alloc.event, ADMIN)
