"""The Rentals pages: orders, lines, and the list of what has been received."""
import os
import re
import shutil
import subprocess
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


def _print(client, line, *unit_ids):
    return client.post(f"{RENTALS}/lines/{line.id}/labels", data={"unit_id": list(unit_ids)},
                       follow_redirects=True).get_data(as_text=True)


def test_ticked_rows_open_the_batch_page(client, inv, line):
    first, second, third = _receive(line, "0001234", "0001235", "0001236")
    route_printer("RENTED_UNIT")
    db.session.commit()
    codes = {r["unit_id"]: r["code"] for r in line_rows(line)}
    login(client, "test:operator")
    page = client.get(f"{RENTALS}/lines/{line.id}").get_data(as_text=True)
    assert f'name="unit_id" value="{first}"' in page
    html = _print(client, line, first, second)
    assert codes[first] in html and codes[second] in html and codes[third] not in html
    assert 'name="printer_id"' in html and f'href="{RENTALS}/lines/{line.id}"' in html
    assert InvPrintJob.query.count() == 0, "the person picks the printer first"


def test_assets_from_another_line_or_retired_are_left_out(client, inv, line):
    other = add_line(line.order, inv.wap, None, 5, "TAG")
    mine, gone = _receive(line, "0001234", "0001235")
    elsewhere, = _receive(other, "0001236")
    codes = {r["unit_id"]: r["code"] for r in line_rows(line) + line_rows(other)}
    set_condition(db.session.get(InvUnit, gone), "RETIRED")
    db.session.commit()
    login(client, "test:operator")
    html = _print(client, line, mine, gone, elsewhere)
    assert codes[mine] in html and codes[gone] not in html and codes[elsewhere] not in html


def test_no_ticks_returns_with_a_message(client, inv, line):
    login(client, "test:operator")
    assert "Tick at least one asset." in _print(client, line)


def test_an_admin_edits_closes_and_deletes(client, inv, line):
    login(client, "test:invadmin")
    order_id, order_url = line.order_id, f"{RENTALS}/{line.order_id}"
    line_url = f"{RENTALS}/lines/{line.id}"

    def post(url, **data):
        return _text(client.post(url, data=data, follow_redirects=True).get_data(as_text=True))

    assert "Vendor B, order 99" in post(f"{order_url}/edit", vendor="Vendor B", reference="99")
    assert "Enter the vendor." in post(f"{order_url}/edit", vendor=" ")
    assert "0 of 7 received" in post(f"{line_url}/edit", item_id=inv.wap.id, model="Model Y",
                                     expected_count="7", scan_mode="SERIAL")
    assert (line.item_id, line.scan_mode) == (inv.wap.id, "SERIAL")
    _receive(line, "0001234")
    page = client.get(order_url).get_data(as_text=True)
    assert f"{line_url}/delete" not in page and f"{order_url}/delete" not in page
    assert "0 of 9" not in post(f"{line_url}/edit", model="Model Z", expected_count="9",
                                scan_mode="TAG")
    assert (line.item_id, line.model, line.expected_count) == (inv.wap.id, "Model Z", 9)
    assert "cannot be deleted" in post(f"{line_url}/delete")
    assert "cannot be deleted" in post(f"{order_url}/delete")
    assert "Closed" in post(f"{order_url}/close", closed="1")
    assert db.session.get(InvRentalOrder, order_id).closed_at is not None
    post(f"{order_url}/close", closed="0")
    assert db.session.get(InvRentalOrder, order_id).closed_at is None


def test_an_admin_deletes_an_empty_line_and_order(client, inv, line):
    login(client, "test:invadmin")
    order_url, line_url = f"{RENTALS}/{line.order_id}", f"{RENTALS}/lines/{line.id}"
    page = client.get(order_url).get_data(as_text=True)
    assert f"{line_url}/delete" in page and f"{order_url}/delete" in page
    assert client.post(f"{line_url}/delete").location.endswith(order_url)
    assert client.post(f"{order_url}/delete").location.endswith(RENTALS)
    assert InvRentalOrder.query.count() == InvRentalLine.query.count() == 0


def test_operators_cannot_edit(client, inv, line):
    login(client, "test:operator")
    for url in (f"{RENTALS}/{line.order_id}", f"{RENTALS}/lines/{line.id}"):
        assert client.post(f"{url}/edit", data={}).status_code == 403
        assert client.post(f"{url}/delete").status_code == 403
    assert client.post(f"{RENTALS}/{line.order_id}/close", data={}).status_code == 403


REFRESH_SCRIPT = r"""
const assert = require('assert');
let boxes = [], sections = [];
const rows = {
  dataset: {url: '/rows?q=0001'}, _html: '', writes: 0,
  get innerHTML() { return this._html; },
  set innerHTML(html) {
    this._html = html; this.writes += 1;
    boxes = [...html.matchAll(/value="(\d+)"/g)].map((m) => ({
      value: m[1], checked: false, focus() { document.activeElement = this; }}));
    sections = [...html.matchAll(/details id="([\w-]+)"/g)].map((m) => ({id: m[1], open: false}));
  },
  contains: (node) => boxes.includes(node),
  querySelectorAll: (what) => (what === 'details[id]' ? sections : boxes)
};
const status = {textContent: ''};
const listeners = {};
let every, now = 0;
Date.now = () => now;
const onVisible = () => listeners.visibilitychange();
globalThis.document = {
  hidden: false, activeElement: null,
  getElementById: (id) => ({'live-rows': rows, 'live-status': status})[id],
  addEventListener: (type, fn) => { listeners[type] = fn; }
};
globalThis.setInterval = (fn, ms) => { every = {fn, ms}; };
const html = (...ids) => ids.map((id) => `<input value="${id}">`).join('');
const calls = [];
let reply = () => Promise.resolve({ok: true, text: () => Promise.resolve(html(3, 2, 1))});
globalThis.fetch = (url, options) => { calls.push([url, options]); return reply(); };
const tick = () => new Promise((r) => setTimeout(r, 0));
rows.innerHTML = html(2, 1);
require(process.env.PAGE_JS);
(async () => {
  assert.equal(every.ms, 10000);
  boxes[1].checked = true; boxes[1].focus();
  every.fn(); await tick();
  assert.equal(calls[0][0], '/rows?q=0001');
  assert.equal(calls[0][1].redirect, 'manual');
  assert.deepEqual(boxes.map((b) => [b.value, b.checked]), [['3', false], ['2', false], ['1', true]]);
  assert.equal(document.activeElement, boxes[2], 'the keyboard stays on the same row');
  const writes = rows.writes;
  every.fn(); await tick();
  assert.equal(rows.writes, writes, 'an unchanged list is left alone');
  for (const bad of [() => Promise.reject(new Error('offline')), () => Promise.resolve({ok: false})]) {
    const good = reply; status.textContent = ''; reply = bad;
    every.fn(); await tick();
    assert.equal(status.textContent, 'Not updating. Reload the page.');
    assert.equal(boxes.length, 3);
    reply = good; every.fn(); await tick();
    assert.equal(status.textContent, '', 'a good refresh clears the warning');
  }
  const sectioned = (n) => () => Promise.resolve({ok: true, text: () => Promise.resolve(
    `<details id="box-1"></details><details id="box-2"></details>${html(n)}`)});
  const listed = reply;
  reply = sectioned(4); every.fn(); await tick();
  sections[1].open = true;
  reply = sectioned(5); every.fn(); await tick();
  assert.deepEqual(sections.map((s) => s.open), [false, true], 'an opened list stays open');
  reply = listed; every.fn(); await tick();
  let finish; reply = () => new Promise((r) => { finish = r; });
  const before = calls.length;
  every.fn(); every.fn();
  assert.equal(calls.length, before + 1, 'one request at a time');
  finish({ok: false}); await tick();
  document.hidden = true; every.fn(); onVisible();
  assert.equal(calls.length, before + 1, 'a hidden tab does not fetch');
  document.hidden = false; onVisible();
  assert.equal(calls.length, before + 2, 'coming back fetches at once');
  finish({ok: true, text: () => Promise.resolve('')}); await tick();
  now = 30 * 60 * 1000 + 1; every.fn();
  assert.equal(calls.length, before + 2, 'an unattended page stops asking');
  assert.equal(status.textContent, 'Paused. Tap the page to keep updating.');
  listeners.pointerdown();
  assert.equal(calls.length, before + 3, 'a tap starts it again');
  console.log('refresh ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_refresh_keeps_ticks_and_search(tmp_path):
    """Runs the page script on a stub DOM under node; it does not drive a browser."""
    path = tmp_path / "refresh_check.js"
    path.write_text(REFRESH_SCRIPT)
    script = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "app", "static", "inventory", "live_rows.js"))
    result = subprocess.run(["node", str(path)], capture_output=True, text=True,
                            env={**os.environ, "PAGE_JS": script})
    assert result.returncode == 0, result.stderr
    assert "refresh ok" in result.stdout


def test_the_line_page_refreshes_with_its_search(client, inv, line):
    login(client, "test:operator")
    page = client.get(f"{RENTALS}/lines/{line.id}?q=0001").get_data(as_text=True)
    assert f'data-url="{RENTALS}/lines/{line.id}/rows?q=0001"' in page
    assert "live_rows.js" in page
