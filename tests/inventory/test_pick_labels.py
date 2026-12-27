"""Kickoff labels: bulk print, reprint, and the sideways 6x4 layout."""
import pytest

from app import db
from app.inventory.ledger import Actor, InventoryError
from app.inventory.pick_labels import (
    PICK_NEEDS_SHEET, finish_pick, kickoff_count, kickoff_fields, print_kickoff_labels,
    reprint_kickoff, tote_fields,
)
from app.inventory.pick_zpl import render_kickoff, render_tote
from app.inventory.picking import PICK_COMPLETE, PICK_PARTIAL, order_lines, pick_for
from app.inventory.printing import render_job
from app.models import (
    InvPick, InvPickEntry, InvPickTote, InvPrinter, InvPrintJob, InvPrintRoute, SupplyOrderDetail,
)
from app.models.constants import INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE
from tests.inventory.helpers import make_container, station_polling, supply_order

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


TOTE_FIELDS = {"department": "Alpha Team", "pickup": TUESDAY, "tote_code": "C-0050",
               "public_id": "TST27-ALPHA-SUP-1", "printer_rooms": []}


def test_tote_zpl_has_two_qrs_and_a_rotated_top_half():
    zpl = render_tote("C-0050", TOTE_FIELDS, 203)
    assert zpl.count("^FDQA,C-0050^FS") == 2 and zpl.count("^XA") == 1
    assert "^PW812" in zpl and "^LL1218" in zpl
    upright = [line for line in zpl.splitlines() if "^A0N" in line]
    turned = [line for line in zpl.splitlines() if "^A0I" in line]
    assert len(upright) == len(turned) == 4
    assert zpl.count("Tote C-0050") == 2


def test_tote_lists_each_printer_room_on_both_halves():
    fields = dict(TOTE_FIELDS, printer_rooms=["Room 301", "Room 302"])
    zpl = render_tote("C-0050", fields, 300)
    assert zpl.count("Printer: Room 301") == 2 and zpl.count("Printer: Room 302") == 2


def test_tote_refuses_a_code_the_scanner_would_not_type():
    with pytest.raises(ValueError):
        render_tote("C 0050", TOTE_FIELDS, 203)


def _picking(alloc, inv, *tote_codes, quantity=40):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, quantity)], pickup_time=TUESDAY)
    pick = pick_for(order)
    totes = []
    for code in tote_codes:
        tote = InvPickTote(pick_id=pick.id, event_cycle_id=pick.event_cycle_id,
                           container_id=make_container(inv, code, kind="BIN").id)
        db.session.add(tote)
        db.session.flush()
        totes.append(tote)
    return order, pick, totes


def _put(pick, tote, order, quantity):
    line = order.lines[0]
    db.session.add(InvPickEntry(pick_id=pick.id, tote_id=tote.id, work_line_id=line.id,
                                item_id=line.supply_detail.item_id, quantity=quantity))
    db.session.flush()


def test_tote_fields_name_the_department_pickup_and_order(alloc, inv):
    _, pick, (tote,) = _picking(alloc, inv, "C-0050")
    assert tote_fields(pick, tote) == TOTE_FIELDS


def test_finish_prints_only_unlabeled_totes(alloc, inv, sheet_route):
    station_polling(sheet_route)
    order, pick, (old, new) = _picking(alloc, inv, "C-0050", "C-0051")
    old.label_printed_at, old.label_rooms = db.func.now(), []
    _put(pick, new, order, 40)
    answer = finish_pick(pick, ADMIN)
    jobs = InvPrintJob.query.all()
    assert [(job.job_type, job.code) for job in jobs] == [(INV_JOB_PICK_TOTE, "C-0051")]
    assert answer == {"state": PICK_COMPLETE, "labels": 1, "short": [], "warn": False,
                      "message": "Complete. 1 tote label printing."}
    assert new.label_printed_at is not None and new.label_rooms == []


def test_finish_twice_prints_no_second_label(alloc, inv, sheet_route):
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    _put(pick, tote, order, 40)
    finish_pick(pick, ADMIN)
    assert finish_pick(pick, ADMIN)["message"] == "Complete."
    assert InvPrintJob.query.count() == 1


def test_finish_reprints_a_tote_whose_printer_rooms_changed(alloc, inv, sheet_route):
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    tote.label_printed_at, tote.label_rooms = db.func.now(), ["Room 301"]
    _put(pick, tote, order, 40)
    assert finish_pick(pick, ADMIN)["labels"] == 1


def test_finish_reports_partial_with_short_count(alloc, inv, sheet_route):
    station_polling(sheet_route)
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    _put(pick, tote, order, 30)
    answer = finish_pick(pick, ADMIN)
    assert answer["state"] == PICK_PARTIAL
    assert answer["message"] == "1 line short. 1 tote label printing."
    assert answer["warn"] is True, "a short line is shown in amber, not green"


def test_finish_with_nothing_picked_asks_first(alloc, inv, sheet_route):
    _, pick, _ = _picking(alloc, inv, "C-0050")
    answer = finish_pick(pick, ADMIN)
    assert answer == {"confirm": "Nothing picked. Finish anyway?"}
    assert pick.finished_at is None and InvPrintJob.query.count() == 0


def test_confirmed_empty_finish_prints_no_label(alloc, inv, sheet_route):
    _, pick, _ = _picking(alloc, inv, "C-0050")
    answer = finish_pick(pick, ADMIN, confirm_empty=True)
    assert answer["labels"] == 0 and pick.finished_at is not None
    assert answer["state"] == PICK_PARTIAL and answer["message"] == "1 line short."


def test_finish_with_nothing_to_pick_does_not_ask(alloc, inv, sheet_route):
    inv.pens.pick_at_pickup = True
    _, pick, _ = _picking(alloc, inv, "C-0050")
    answer = finish_pick(pick, ADMIN)
    assert answer["state"] == PICK_COMPLETE and pick.finished_at is not None


def test_empty_tote_gets_no_label(alloc, inv, sheet_route):
    order, pick, (full, _) = _picking(alloc, inv, "C-0050", "C-0051")
    _put(pick, full, order, 40)
    answer = finish_pick(pick, ADMIN)
    assert answer["labels"] == 1
    assert [job.code for job in InvPrintJob.query.all()] == ["C-0050"]


def test_finish_lists_short_lines(alloc, inv, sheet_route):
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    _put(pick, tote, order, 36)
    assert finish_pick(pick, ADMIN)["short"] == [{"words": "Blue Pen", "short": 4}]


def test_finish_says_offline_when_the_station_is_unseen(alloc, inv, sheet_route):
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    _put(pick, tote, order, 40)
    answer = finish_pick(pick, ADMIN)
    assert answer["message"] == (
        "Complete. Tote label not printed: see a team lead or inventory admin.")
    assert answer["warn"] is True


def test_finish_offline_counts_more_than_one_label(alloc, inv, sheet_route):
    order, pick, (first, second) = _picking(alloc, inv, "C-0050", "C-0051")
    _put(pick, first, order, 20)
    _put(pick, second, order, 20)
    assert finish_pick(pick, ADMIN)["message"] == (
        "Complete. 2 tote labels not printed: see a team lead or inventory admin.")


def test_render_job_uses_the_tote_layout(alloc, inv, sheet_route):
    order, pick, (tote,) = _picking(alloc, inv, "C-0050")
    _put(pick, tote, order, 40)
    finish_pick(pick, ADMIN)
    assert render_job(InvPrintJob.query.one()).count("^FDQA,C-0050^FS") == 2
