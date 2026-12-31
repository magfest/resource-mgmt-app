"""Scanner routes that receive rented assets."""
from datetime import datetime

import pytest

from app import db
from app.inventory.rentals import add_line, create_order
from app.inventory.shifts import start_shift
from app.models import EventCycle, InvPrintJob, InvUnit
from app.models.constants import INV_JOB_RENTED_UNIT

from tests.inventory.helpers import enrolled_client, make_container, route_printer

RENTAL = "/inv/scan/api/rental"
_n = [0]


def _rid():
    _n[0] += 1
    return f"rental-{_n[0]}"


def _event(code, default):
    event = EventCycle(code=code, name=code, is_default=default, sort_order=1)
    db.session.add(event)
    db.session.flush()
    return event


def _line(inv, event, vendor="Vendor A", mode="TAG"):
    order = create_order(event.id, vendor, "1234", None, "test:invadmin")
    return add_line(order, inv.laptop, "Model X", 200, mode)


@pytest.fixture
def line(client, inv):
    line = _line(inv, _event("TST27", True))
    route_printer(INV_JOB_RENTED_UNIT)
    start_shift(enrolled_client(client, station_code="RECEIVE"), "test:operator")
    db.session.commit()
    return line


def _post(client, path, **body):
    return client.post(RENTAL + path, json=body).get_json()


def _receive(client, line, **kw):
    return _post(client, "/receive", **{"client_request_id": _rid(), "line_id": line.id, **kw})


def test_lines_lists_open_rentals_of_the_current_event(client, inv, line):
    _line(inv, line.order.event_cycle, vendor="Vendor B").order.closed_at = datetime.utcnow()
    _line(inv, _event("TST26", False), vendor="Vendor C")
    db.session.commit()
    _receive(client, line, tag="0001234")
    r = _post(client, "/lines")
    assert r["ok"] and r["lines"] == [{
        "id": line.id, "vendor": "Vendor A", "reference": "1234", "item": inv.laptop.item_name,
        "model": "Model X", "received": 1, "expected": 200, "scan_mode": "TAG"}]


def test_lines_needs_a_default_event(client, line):
    line.order.event_cycle.is_default = False
    db.session.commit()
    r = _post(client, "/lines")
    assert r["ok"] is False and "No default event is set" in r["message"]


def test_a_receipt_keeps_the_tag_and_location_and_prints_nothing(client, inv, line):
    dock = make_container(inv, "C001", name="Dock")
    db.session.commit()
    r = _receive(client, line, tag="0001234", container_code="C001")
    assert r["ok"] and r["code"].startswith("R") and r["tag"] == "0001234"
    assert (r["received"], r["expected"], r["label"]) == (1, 200, None)
    assert db.session.get(InvUnit, r["unit_id"]).current_container_id == dock.id
    assert InvPrintJob.query.count() == 0


def test_a_retried_scan_makes_one_asset(client, line):
    first = _receive(client, line, tag="0001234", client_request_id="same")
    again = _receive(client, line, tag="0001234", client_request_id="same")
    assert first["ok"] and first == again and InvUnit.query.count() == 1


def test_a_closed_rental_refuses_the_next_scan(client, line):
    line.order.closed_at = datetime.utcnow()
    db.session.commit()
    r = _receive(client, line, tag="0001234")
    assert r["ok"] is False and r["message"] == "That rental is closed."
    assert InvUnit.query.count() == 0


def test_check_refuses_a_repeat_before_the_serial_step(client, line):
    assert _post(client, "/check", line_id=line.id, step="tag", code="0001234")["ok"] is True
    code = _receive(client, line, tag="0001234")["code"]
    r = _post(client, "/check", line_id=line.id, step="tag", code="0001234")
    assert r["ok"] is False and r["already"]["code"] == code


@pytest.mark.parametrize("line_id", [None, "1", True, 999999])
def test_a_line_that_does_not_exist_is_refused(client, line, line_id):
    for path in ("/check", "/receive"):
        r = _post(client, path, client_request_id=_rid(), line_id=line_id, step="tag",
                  code="0001234", tag="0001234")
        assert r["ok"] is False and r["message"] == "Pick a rental."


def test_only_a_true_print_label_prints(client, line):
    r = _receive(client, line, print_label="yes")
    assert r["ok"] is False and r["message"] == "No tag or serial. It needs a label."
    r = _receive(client, line, print_label=True)
    assert r["ok"] and r["label"]["code"] == r["code"]
    assert InvPrintJob.query.one().job_type == INV_JOB_RENTED_UNIT


def test_receive_needs_a_name(client, inv):
    line = _line(inv, _event("TST27", True))
    enrolled_client(client, station_code="RECEIVE")
    db.session.commit()
    r = _receive(client, line, tag="0001234")
    assert r["ok"] is False and r["need_name"] is True and InvUnit.query.count() == 0


def test_undo_returns_the_new_count_and_names_no_label(client, line):
    _receive(client, line, tag="0001234")
    second = _receive(client, line, tag="0001235")
    r = client.post("/inv/scan/api/receive/undo", json={
        "client_request_id": _rid(), "unit_id": second["unit_id"]}).get_json()
    assert r["ok"] and r["received"] == 1 and r["message"] == ""
    assert _receive(client, line, tag="0001235")["ok"], "an undone tag can be scanned again"


def test_the_owned_side_refuses_a_rental_tag(client, inv, line):
    received = _receive(client, line, tag="0001234")
    route_printer("OWNED_UNIT", name="Owned")
    db.session.commit()
    url = "/inv/scan/api/receive"
    for r in (client.post(f"{url}/check-tag", json={"tag": "0001234"}).get_json(),
              client.post(url, json={"client_request_id": _rid(), "item_id": inv.laptop.id,
                                     "tag": "0001234"}).get_json()):
        assert r["ok"] is False and r["already"]["code"] == received["code"]
    assert InvUnit.query.count() == 1


def test_reprint_prints_a_rental(client, line):
    received = _receive(client, line, tag="0001234")
    r = client.post("/inv/scan/api/receive/reprint", json={
        "client_request_id": _rid(), "unit_id": received["unit_id"]}).get_json()
    job = InvPrintJob.query.one()
    assert r["ok"] and job.job_type == INV_JOB_RENTED_UNIT and job.code == received["code"]
