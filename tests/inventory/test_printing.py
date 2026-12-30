"""The print job queue: routing, collection order, timeouts and cancellation."""
from datetime import datetime, timedelta

import pytest

from app import db
from app.inventory.devices import enroll_device
from app.inventory.ledger import Actor, InventoryError
from app.inventory.printing import (
    CLAIM_TIMEOUT, COLLECT_LIMIT, cancel_batch, cancel_job, collect_jobs,
    printer_for, printer_status, report_job, request_label,
)
from app.models import InvPrinter, InvPrintJob, InvPrintRoute
from app.models.constants import (
    INV_JOB_CANCELLED, INV_JOB_CLAIMED,
    INV_JOB_FAILED, INV_JOB_OWNED_UNIT, INV_JOB_QUEUED, INV_JOB_RENTED_UNIT,
    INV_JOB_SENT, INV_JOB_SOURCE_BATCH, INV_JOB_SOURCE_SCAN, INV_STATION_PRINT,
)

T0 = datetime(2026, 11, 7, 12, 0, 0)
NO_ONE = Actor(user_id="test:invadmin")


def _printer(name, device, job_type=None):
    printer = InvPrinter(name=name, dpi=203, width_in=2, height_in=1,
                         device_id=device.id, device_name=name)
    db.session.add(printer)
    db.session.flush()
    if job_type:
        db.session.add(InvPrintRoute(job_type=job_type, printer_id=printer.id))
        db.session.flush()
    return printer


def _station(name="Print PC"):
    device, _ = enroll_device(name, "test:invadmin", station_code=INV_STATION_PRINT)
    return device


def _ask(source=INV_JOB_SOURCE_SCAN, **kw):
    return request_label(INV_JOB_OWNED_UNIT, kw.pop("code", "FOP-1"), {"name": "Laptop"},
                         NO_ONE, source, **kw)


def test_job_type_chooses_the_printer_and_a_missing_route_is_refused(inv):
    device = _station()
    permanent = _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    job = _ask()
    assert job.printer_id == permanent.id and job.status == INV_JOB_QUEUED
    assert job.performed_by_user_id == "test:invadmin"
    with pytest.raises(InventoryError) as err:
        request_label(INV_JOB_RENTED_UNIT, "FOP-2", {}, NO_ONE, INV_JOB_SOURCE_SCAN)
    assert str(err.value) == (
        "No printer is set for rented asset labels. Ask an inventory admin to set one on Printers.")


def test_an_inactive_printer_counts_as_no_route(inv):
    permanent = _printer("Permanent", _station(), INV_JOB_OWNED_UNIT)
    permanent.is_active = False
    with pytest.raises(InventoryError):
        printer_for(INV_JOB_OWNED_UNIT)


def test_scans_are_collected_ahead_of_an_older_batch(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    for n in range(3):
        _ask(INV_JOB_SOURCE_BATCH, code=f"B-{n}", batch_id="b1")
    scan = _ask(INV_JOB_SOURCE_SCAN, code="S-1")
    jobs = collect_jobs(device, now=T0)
    assert jobs[0].id == scan.id and len(jobs) == 4
    assert all(j.status == INV_JOB_CLAIMED and j.claimed_at == T0 for j in jobs)


def test_a_station_collects_at_most_ten_and_only_its_own_printers(inv):
    a, b = _station("A"), _station("B")
    _printer("Permanent", a, INV_JOB_OWNED_UNIT)
    _printer("Removable", b, INV_JOB_RENTED_UNIT)
    for n in range(12):
        _ask(code=f"A-{n}")
    other = request_label(INV_JOB_RENTED_UNIT, "R-1", {}, NO_ONE, INV_JOB_SOURCE_SCAN)
    jobs = collect_jobs(a, now=T0)
    assert len(jobs) == COLLECT_LIMIT == 10
    assert other.id not in {j.id for j in jobs}
    assert other.status == INV_JOB_QUEUED


def test_collecting_with_no_printers_still_records_the_visit(inv):
    device = _station()
    assert collect_jobs(device, now=T0) == []
    assert device.last_seen_at == T0


def test_a_claim_with_no_report_fails_after_a_minute_and_is_not_resent(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    job = _ask()
    assert collect_jobs(device, now=T0) == [job]
    assert collect_jobs(device, now=T0 + CLAIM_TIMEOUT + timedelta(seconds=1)) == []
    assert job.status == INV_JOB_FAILED
    assert job.error == "No report from the print station."
    assert job.finished_at is not None


def test_a_claim_on_a_deactivated_printer_still_fails(inv):
    station = _station()
    printer = _printer("Main", station, INV_JOB_OWNED_UNIT)
    job = _ask()
    collect_jobs(station, now=T0)
    printer.is_active = False
    collect_jobs(station, now=T0 + CLAIM_TIMEOUT + timedelta(seconds=1))
    assert job.status == INV_JOB_FAILED


def test_a_claim_inside_the_timeout_is_left_alone(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    job = _ask()
    collect_jobs(device, now=T0)
    collect_jobs(device, now=T0 + timedelta(seconds=30))
    assert job.status == INV_JOB_CLAIMED


def test_a_failed_job_keeps_its_error_and_a_sent_job_finishes(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    bad, good = _ask(code="X-1"), _ask(code="X-2")
    collect_jobs(device, now=T0)
    report_job(bad, False, "Printer offline", now=T0 + timedelta(seconds=2))
    report_job(good, True, now=T0 + timedelta(seconds=3))
    assert (bad.status, bad.error) == (INV_JOB_FAILED, "Printer offline")
    assert good.status == INV_JOB_SENT and good.error is None
    assert good.finished_at == T0 + timedelta(seconds=3)
    # A late report on a finished job changes nothing.
    report_job(good, False, "Late", now=T0 + timedelta(seconds=9))
    assert good.status == INV_JOB_SENT and good.error is None


def test_a_repeated_request_id_creates_no_second_job(inv):
    _printer("Permanent", _station(), INV_JOB_OWNED_UNIT)
    first = _ask(client_request_id="req-1")
    second = _ask(client_request_id="req-1")
    assert first.id == second.id
    assert db.session.query(InvPrintJob).count() == 1


def test_cancelling_a_batch_only_touches_queued_jobs(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    jobs = [_ask(INV_JOB_SOURCE_BATCH, code=f"B-{n}", batch_id="b9") for n in range(3)]
    jobs[0].status = INV_JOB_CLAIMED
    assert cancel_batch("b9") == 2
    assert jobs[0].status == INV_JOB_CLAIMED
    assert {j.status for j in jobs[1:]} == {INV_JOB_CANCELLED}


def test_cancel_job_refuses_a_job_that_is_not_queued(inv):
    device = _station()
    _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    job = _ask()
    collect_jobs(device, now=T0)
    with pytest.raises(InventoryError):
        cancel_job(job)
    queued = _ask(code="Q-1")
    cancel_job(queued)
    assert queued.status == INV_JOB_CANCELLED and queued.finished_at is not None


def test_status_reports_an_absent_station_and_waiting_jobs(inv):
    device = _station()
    printer = _printer("Permanent", device, INV_JOB_OWNED_UNIT)
    _ask(code="W-1")
    _ask(code="W-2")
    device.last_seen_at = T0 - timedelta(seconds=16)
    assert printer_status(printer, now=T0) == {"station_seen": False, "waiting": 2}
    device.last_seen_at = T0 - timedelta(seconds=5)
    assert printer_status(printer, now=T0)["station_seen"] is True


def _unit(inv, idents, **kw):
    from app.inventory.ledger import add_unit
    unit = add_unit(inv.laptop, None, NO_ONE, idents)
    for key, value in kw.items():
        setattr(unit, key, value)
    db.session.flush()
    return unit


def test_unit_number_is_the_a_code_and_never_the_tag(inv):
    from app.inventory.printing import unit_number
    from app.inventory.ledger import add_identifier
    unit = _unit(inv, [("FESTOPS_LABEL", "A001")])
    add_identifier(unit, "MAGFEST_TAG", "FEST00001")
    assert unit_number(unit) == "A001"
    for ident in unit.identifiers:
        if ident.kind == "FESTOPS_LABEL":
            ident.retired_at = T0
    assert unit_number(unit) is None







def test_local_today_is_a_date():
    from datetime import date
    from app.inventory.printing import local_today
    assert isinstance(local_today(), date)


def _gear_unit(inv, name=None):
    from app.inventory.names import set_unit_name
    from app.inventory.unit_fields import set_unit_value
    from tests.inventory.helpers import seed_gear_kind
    kind = seed_gear_kind("TV", "TV", [("BRAND", "Brand", "TEXT", None)])
    inv.laptop.gear_kind_id = kind.id
    db.session.flush()
    db.session.refresh(inv.laptop)
    unit = _unit(inv, [("FESTOPS_LABEL", "A001")])
    set_unit_value(unit, kind.fields[0], "Sony")
    if name:
        set_unit_name(unit, name)
    return unit




def test_renaming_a_unit_counts_as_changed_details(inv):
    from app.inventory.names import set_unit_name
    from app.inventory.printing import (
        INV_JOB_SOURCE_SCAN, fields_for_unit, reprint_options,
    )
    from datetime import date
    unit = _gear_unit(inv, "MAG-TV-001")
    device = _station()
    _printer("Zebra", device, INV_JOB_OWNED_UNIT)
    request_label(INV_JOB_OWNED_UNIT, "A001", fields_for_unit(unit), NO_ONE,
                  INV_JOB_SOURCE_SCAN, printed_date=date(2026, 11, 7), unit=unit)
    assert reprint_options(unit)["details_changed"] is False
    set_unit_name(unit, "MAG-TV-002")
    db.session.flush()
    assert reprint_options(unit)["details_changed"] is True



def _printed_rows(job):
    import re
    from app.inventory.printing import render_job
    z = render_job(job)
    return z, set(re.findall(r"\^FD([^^]+)\^FS", z))


ON = {"on_label": True}


@pytest.fixture
def printer(inv):
    """A routed 300 dpi 4 x 2 in printer, the GX430t the labels are laid out for."""
    printer = _printer("GX430t", _station(), INV_JOB_OWNED_UNIT)
    printer.dpi, printer.width_in, printer.height_in = 300, 4, 2
    db.session.add(InvPrintRoute(job_type=INV_JOB_RENTED_UNIT, printer_id=printer.id))
    db.session.flush()
    return printer


def _named_printer(inv, ident_rows, model="MFC-L2820DW", **kw):
    from app.inventory.names import set_unit_name
    from app.inventory.unit_fields import set_unit_value
    from tests.inventory.helpers import seed_gear_kind
    kind = seed_gear_kind("PRINTER", "Printer", [
        ("MODEL", "Model", "TEXT", None),
        ("PRINT", "Print", "CHOICE", [("Black and white", "BW"), ("Color", "C")], ON),
        ("USB", "USB", "BOOL", None, {"on_label": True, "label_text": "USB"}),
        ("DUPLEX", "Duplex", "BOOL", None, {"on_label": True, "label_text": "DUPLEX"}),
    ])
    inv.laptop.item_name = "Laser Printer"
    inv.laptop.gear_kind_id = kind.id
    db.session.flush()
    db.session.refresh(inv.laptop)
    unit = _unit(inv, ident_rows, **kw)
    model_f, prints, usb, duplex = kind.fields
    set_unit_value(unit, model_f, model)
    set_unit_value(unit, prints, "Black and white")
    set_unit_value(unit, usb, "yes")
    set_unit_value(unit, duplex, "yes")
    set_unit_name(unit, "MAG-PNTR-007")
    db.session.flush()
    return unit


def _inside_at(z, printer):
    import re
    pw, ll = round(float(printer.width_in) * printer.dpi), round(float(printer.height_in) * printer.dpi)
    for line in z.splitlines():
        m = re.match(r"\^FO(-?\d+),(-?\d+)", line)
        if m:
            assert 0 <= int(m.group(1)) < pw and 0 <= int(m.group(2)) < ll, line


SPEC_LINE = "Laser Printer (BW, USB, DUPLEX)"







def test_an_original_date_reprint_of_a_named_unit_keeps_the_original_date(inv, printer):
    from datetime import date
    from app.inventory.printing import (
        REPRINT_ORIGINAL_DATE, fields_for_unit, render_job, reprint,
    )
    unit = _named_printer(inv, [("FESTOPS_LABEL", "A001"), ("SERIAL", "PF04CKVR")])
    request_label(INV_JOB_OWNED_UNIT, "A001", fields_for_unit(unit), NO_ONE,
                  INV_JOB_SOURCE_SCAN, printed_date=date(2026, 10, 2), unit=unit)
    again = reprint(unit, REPRINT_ORIGINAL_DATE, NO_ONE)
    assert again.printed_date == date(2026, 10, 2)
    assert "^FDMAG-PNTR-007^FS" in render_job(again)


def test_unit_fields_hold_the_name_tag_serial_and_model(inv, printer):
    from app.inventory.printing import FOOTER_OWNED, fields_for_unit
    unit = _named_printer(inv, [("FESTOPS_LABEL", "A001"), ("MAGFEST_TAG", "FEST00001"),
                                ("SERIAL", "PF04CKVR")])
    assert fields_for_unit(unit) == {
        "title": "MAG-PNTR-007", "footer": FOOTER_OWNED,
        "rows": [["Asset tag", "FEST00001"], ["Serial", "PF04CKVR"],
                 ["Model", "MFC-L2820DW"]]}


def test_an_unnamed_unit_is_titled_by_its_item_and_blanks_are_left_out(inv):
    from app.inventory.printing import FOOTER_OWNED, fields_for_unit
    unit = _unit(inv, [("FESTOPS_LABEL", "A001")])
    assert fields_for_unit(unit) == {"title": "Laptop", "rows": [], "footer": FOOTER_OWNED}


def test_a_rented_unit_shows_its_vendor_tag_and_the_rented_footer(inv):
    from app.inventory.printing import FOOTER_RENTED, fields_for_unit
    unit = _unit(inv, [("VENDOR_TAG", "A0038"), ("SERIAL", "SN1")], ownership="RENTED",
                 vendor_name="Vendor A")
    fields = fields_for_unit(unit)
    assert fields["rows"] == [["Vendor tag", "Vendor A: A0038"], ["Serial", "SN1"]]
    assert fields["footer"] == FOOTER_RENTED


def test_item_and_container_fields(inv):
    from app.inventory.printing import fields_for_container, fields_for_item
    from tests.inventory.helpers import make_container
    inv.pens.unit = "box of 12"
    assert fields_for_item(inv.pens) == {"title": "Blue Pen", "count_by": "box of 12"}
    assert fields_for_container(make_container(inv, "C001", name="Main")) == {
        "caption": "Pallet", "title": "Main"}
    assert fields_for_container(make_container(inv, "C002")) == {"caption": "Pallet"}


def test_render_job_picks_the_layout_from_the_job_type_and_code(inv, printer):
    from app.inventory.printing import (
        fields_for_container, fields_for_item, fields_for_unit, render_job,
    )
    from app.models.constants import INV_JOB_CONTAINER, INV_JOB_ITEM
    from tests.inventory.helpers import make_container
    for job_type in (INV_JOB_CONTAINER, INV_JOB_ITEM):
        db.session.add(InvPrintRoute(job_type=job_type, printer_id=printer.id))
    db.session.flush()
    unit = _unit(inv, [("FESTOPS_LABEL", "A001"), ("SERIAL", "SN1")])
    asset = render_job(request_label(INV_JOB_OWNED_UNIT, "A001", fields_for_unit(unit),
                                     NO_ONE, INV_JOB_SOURCE_SCAN))
    assert "^FDReturn to MAGFest FestOps^FS" in asset and "^FDSN1^FS" in asset
    item = render_job(request_label(INV_JOB_ITEM, "Q01A", fields_for_item(inv.pens),
                                    NO_ONE, INV_JOB_SOURCE_SCAN))
    assert "^FDCOUNT BY: each^FS" in item
    box = make_container(inv, "C001", kind="BIN", name="Cables")
    tote = render_job(request_label(INV_JOB_CONTAINER, "C001", fields_for_container(box),
                                    NO_ONE, INV_JOB_SOURCE_SCAN))
    assert "^FDBIN^FS" in tote and "^FDCables^FS" in tote
    zone = make_container(inv, "P001", kind="LOCATION", name="Zone B")
    place = render_job(request_label(INV_JOB_CONTAINER, "P001", fields_for_container(zone),
                                     NO_ONE, INV_JOB_SOURCE_SCAN))
    assert "^FDZone B^FS" in place and "LOCATION" not in place


def test_jobs_queued_with_the_old_fields_print_on_the_new_layout(inv, printer):
    from app.inventory.printing import render_job
    from app.models.constants import INV_JOB_CONTAINER
    db.session.add(InvPrintRoute(job_type=INV_JOB_CONTAINER, printer_id=printer.id))
    db.session.flush()
    unit_job = request_label(
        INV_JOB_OWNED_UNIT, "A001",
        {"rows": [["Item", "Laptop"], ["Serial", "SN1"]], "footer": "Return to MAGFest FestOps",
         "spec": "Laptop (BW)"}, NO_ONE, INV_JOB_SOURCE_SCAN)
    z = render_job(unit_job)
    assert "^FDLaptop^FS" in z and "^FDSN1^FS" in z and "Laptop (BW)" not in z
    box_job = request_label(INV_JOB_CONTAINER, "C001",
                            {"rows": [["Kind", "Tote"], ["Name", "Cables"]], "footer": None},
                            NO_ONE, INV_JOB_SOURCE_SCAN)
    z = render_job(box_job)
    assert "^FDTOTE^FS" in z and "^FDCables^FS" in z


def test_an_asset_job_on_a_2x1_printer_fails_with_a_reason(inv):
    from app.inventory.printing import fields_for_unit, render_job
    from app.inventory.zpl import NEEDS_WIDE
    _printer("Small", _station(), INV_JOB_OWNED_UNIT)
    unit = _unit(inv, [("FESTOPS_LABEL", "A001")])
    job = request_label(INV_JOB_OWNED_UNIT, "A001", fields_for_unit(unit), NO_ONE,
                        INV_JOB_SOURCE_SCAN)
    with pytest.raises(ValueError, match=NEEDS_WIDE):
        render_job(job)


def test_a_container_whose_number_no_label_can_print_is_refused(inv):
    from app.inventory.printing import print_container
    from tests.inventory.helpers import make_container
    box = make_container(inv, "C001")
    box.label_code = "badéé"
    with pytest.raises(InventoryError, match="^A label cannot print this number.$"):
        print_container(box, NO_ONE)
