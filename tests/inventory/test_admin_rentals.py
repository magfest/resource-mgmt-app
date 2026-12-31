"""The Rentals pages: orders, lines, and the list of what has been received."""
import re
from html import unescape

import pytest
from sqlalchemy import event as sa_event

from app import db
from app.inventory.devices import enroll_device
from app.inventory.ledger import Actor, set_condition
from app.inventory.receive import reprint_unit
from app.inventory.rentals import add_line, create_order, line_rows, receive_rental
from app.inventory.shifts import start_shift
from app.models import EventCycle, InvPrintJob, InvRentalLine, InvRentalOrder, InvUnit
from tests.inventory.helpers import login, route_printer

RENTALS = "/inv/admin/rentals"
ACTOR = Actor(user_id="test:operator")


@pytest.fixture
def event(inv):
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    db.session.add(event)
    db.session.commit()
    return event


@pytest.fixture
def line(inv, event):
    order = create_order(event.id, "Vendor A", "1234", None, "test:invadmin")
    line = add_line(order, inv.laptop, "Model X", 200, "BOTH")
    db.session.commit()
    return line


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _receive(line, *tags):
    ids = [receive_rental(line.id, ACTOR, tag=tag)["unit_id"] for tag in tags]
    db.session.commit()
    return ids


def test_an_admin_creates_a_rental_and_a_line(client, inv, event):
    login(client, "test:invadmin")
    r = client.post(RENTALS, data={"event_cycle_id": event.id, "vendor": "Vendor A",
                                   "reference": "1234"})
    order = InvRentalOrder.query.one()
    assert r.location.endswith(f"{RENTALS}/{order.id}")
    r = client.post(f"{RENTALS}/{order.id}/lines", data={
        "item_id": inv.laptop.id, "model": "Model X", "expected_count": "200",
        "scan_mode": "TAG"}, follow_redirects=True)
    made = InvRentalLine.query.one()
    assert (made.item_id, made.model, made.expected_count, made.scan_mode) == (
        inv.laptop.id, "Model X", 200, "TAG")
    text = _text(r.get_data(as_text=True))
    assert "Vendor A" in text and "Laptop" in text and "0 of 200 received" in text


def test_bad_input_says_why_and_saves_nothing(client, inv, event):
    login(client, "test:invadmin")
    r = client.post(RENTALS, data={"event_cycle_id": event.id, "vendor": " "},
                    follow_redirects=True)
    assert "Enter the vendor." in r.get_data(as_text=True)
    r = client.post(RENTALS, data={"event_cycle_id": 999, "vendor": "Vendor A"},
                    follow_redirects=True)
    assert "Pick an event." in r.get_data(as_text=True)
    assert InvRentalOrder.query.count() == 0


def test_an_operator_can_view_but_not_create(client, inv, line):
    login(client, "test:operator")
    order_url = f"{RENTALS}/{line.order_id}"
    for url in (RENTALS, order_url):
        r = client.get(url)
        assert r.status_code == 200
        assert 'method="post"' not in r.get_data(as_text=True).split("<h1", 1)[1]
    assert client.get(f"{RENTALS}/lines/{line.id}").status_code == 200
    assert client.post(RENTALS, data={"vendor": "X"}).status_code == 403
    assert client.post(f"{order_url}/lines", data={}).status_code == 403
    login(client, "test:nobody")
    assert client.get(RENTALS).status_code == 403
    assert client.get(f"{RENTALS}/lines/{line.id}/rows").status_code == 403


def test_the_line_page_shows_counts_and_newest_first(client, inv, line):
    first, second = _receive(line, "0001234", "0001235")
    login(client, "test:operator")
    html = client.get(f"{RENTALS}/lines/{line.id}").get_data(as_text=True)
    text = _text(html)
    assert "2 of 200 received, 198 to come" in text
    assert text.index("0001235") < text.index("0001234")
    assert f"/inv/admin/units/{second}" in html and "Operator" in text
    line.expected_count = 1
    db.session.commit()
    rows = _text(client.get(f"{RENTALS}/lines/{line.id}/rows").get_data(as_text=True))
    assert "2 of 1 received, 1 extra" in rows and "<h1" not in rows
    set_condition(db.session.get(InvUnit, first), "RETIRED")
    db.session.commit()
    rows = _text(client.get(f"{RENTALS}/lines/{line.id}/rows").get_data(as_text=True))
    assert "1 of 1 received" in rows and "0001234" not in rows


def test_search_finds_a_tag_serial_or_r_code(inv, line):
    unit_id, _ = _receive(line, "0001234", "0009999")
    receive_rental(line.id, ACTOR, serial="SER-1")
    code = next(r["code"] for r in line_rows(line) if r["unit_id"] == unit_id)
    assert [r["tag"] for r in line_rows(line, "1234")] == ["0001234"]
    assert [r["serial"] for r in line_rows(line, "ser-")] == ["SER-1"]
    assert unit_id in [r["unit_id"] for r in line_rows(line, f" {code.lower()} ")]
    assert line_rows(line, "nothing") == []


def test_label_words_follow_the_last_job(inv, line):
    unit_id, = _receive(line, "0001234")
    assert line_rows(line)[0]["label"] == ""
    route_printer("RENTED_UNIT")
    reprint_unit(unit_id, ACTOR)
    job = InvPrintJob.query.one()
    for status, word in (("QUEUED", "Waiting"), ("CLAIMED", "Waiting"), ("SENT", "Printed"),
                         ("FAILED", "Failed"), ("CANCELLED", "")):
        job.status = status
        db.session.flush()
        assert line_rows(line)[0]["label"] == word


def test_a_scanner_receipt_names_the_person_on_shift(inv, line):
    device, _ = enroll_device("Scanner 1", "test:invadmin", station_code="RECEIVE")
    shift = start_shift(device, "test:operator")
    db.session.flush()
    receive_rental(line.id, Actor(device_id=device.id, shift_id=shift.id), tag="0001234")
    assert line_rows(line)[0]["who"].startswith("Operator")


def _queries(line):
    seen = []

    def count(*args):
        seen.append(args[2])

    db.session.commit()
    line = db.session.get(InvRentalLine, line.id)
    sa_event.listen(db.engine, "before_cursor_execute", count)
    try:
        line_rows(line)
    finally:
        sa_event.remove(db.engine, "before_cursor_execute", count)
    return len(seen)


def test_rows_do_not_query_per_asset(inv, line):
    _receive(line, *(f"T{n}" for n in range(3)))
    few = _queries(line)
    _receive(line, *(f"U{n}" for n in range(27)))
    assert _queries(line) == few


def test_home_links_to_rentals(client, inv):
    login(client, "test:operator")
    assert f'href="{RENTALS}"' in client.get("/inv/").get_data(as_text=True)
