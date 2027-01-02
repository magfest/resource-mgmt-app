"""Owned receive: units, labels, refusals, undo and reprint."""
import os
import shutil
import subprocess
from datetime import datetime

import pytest

from app import db
from app.inventory.devices import enroll_device
from app.inventory.ledger import Actor, replace_number, set_condition
from app.inventory.shifts import start_shift
from app.models import (
    InvDevice, InvItemTotal, InvMovement, InvPrinter, InvPrintJob, InvPrintRoute,
    InvStock, InvUnit, InvUnitIdentifier, SupplyItem,
)
from app.models.constants import INV_JOB_OWNED_UNIT
from tests.inventory.helpers import print_codes, enrolled_client, make_container

RECEIVE = "/inv/scan/api/receive"
_n = [0]


def _rid():
    _n[0] += 1
    return f"rcv-{_n[0]}"


def _printer(seen=True):
    station, _ = enroll_device("Print PC", "test:invadmin", station_code="PRINT")
    if seen:
        station.last_seen_at = datetime.utcnow()
    printer = InvPrinter(name="Perm", dpi=203, width_in=2, height_in=3,
                         device_id=station.id, device_name="Perm")
    db.session.add(printer)
    db.session.flush()
    db.session.add(InvPrintRoute(job_type=INV_JOB_OWNED_UNIT, printer_id=printer.id))
    db.session.commit()
    return printer


@pytest.fixture
def rc(client, inv):
    _printer()
    device = enrolled_client(client, station_code="RECEIVE")
    start_shift(device, "test:operator")
    db.session.commit()
    return inv


def _post(client, inv, **kw):
    body = {"client_request_id": _rid(), "item_id": inv.laptop.id}
    body.update(kw)
    return client.post(RECEIVE, json=body).get_json()


def test_tag_and_serial_create_the_unit_and_queue_its_label(client, rc):
    r = _post(client, rc, tag="FEST00001", serial="S1")
    assert r["ok"] is True and r["code"].startswith("A") and r["station_seen"] is True
    unit = db.session.get(InvUnit, r["unit_id"])
    kinds = {i.kind: i.value for i in unit.identifiers}
    assert kinds == {"FESTOPS_LABEL": r["code"], "MAGFEST_TAG": "FEST00001", "SERIAL": "S1"}
    job = InvPrintJob.query.one()
    assert job.code == r["code"] and job.source == "SCAN" and job.id == r["job_id"]
    assert job.printed_date is not None and job.unit_id == unit.id
    assert ["Serial", "S1"] in job.fields["rows"]


def test_a_sign_in_card_is_refused_as_a_tag_or_a_serial(client, rc):
    for kw in ({"tag": "OP-ABCDEFGHJKMN", "serial": "S1"}, {"serial": "op-abcdefghjkmn"}):
        r = _post(client, rc, **kw)
        assert r == {"ok": False, "message": "That is a sign-in card."}, kw
    assert InvUnit.query.count() == 0 and InvUnitIdentifier.query.count() == 0
    assert InvPrintJob.query.count() == 0


def test_skipping_the_tag_generates_a_u_number(client, rc):
    r = _post(client, rc, serial="S1")
    assert r["code"][0] == "A" and len(r["code"]) == 4
    kinds = {i.kind for i in db.session.get(InvUnit, r["unit_id"]).identifiers}
    assert kinds == {"FESTOPS_LABEL", "SERIAL"}
    second = _post(client, rc)["code"]
    assert second[0] == "A" and second != r["code"]


def test_a_received_unit_is_reported_and_nothing_is_created(client, rc):
    first = _post(client, rc, tag="FEST00001", serial="S1")
    again = _post(client, rc, tag="FEST00002", serial="s1")
    assert again["ok"] is False
    assert again["already"]["code"] == first["code"]
    assert again["already"]["unit_id"] == first["unit_id"]
    assert InvUnit.query.count() == 1 and InvPrintJob.query.count() == 1
    from app.models import InvScanRequest
    assert InvScanRequest.query.count() == 1


def test_a_tag_on_another_item_names_that_unit(client, rc):
    first = _post(client, rc, tag="FEST00001")
    other = _post(client, rc, tag="FEST00001", item_id=rc.wap.id)
    assert other["ok"] is False and other["already"]["unit_id"] == first["unit_id"]
    assert other["already"]["item_name"] == "Laptop"
    assert InvUnit.query.count() == 1


def test_the_same_serial_on_a_different_item_is_allowed(client, rc):
    _post(client, rc, serial="S1")
    assert _post(client, rc, serial="S1", item_id=rc.wap.id)["ok"] is True


def test_a_retired_unit_does_not_block_its_tag(client, rc):
    first = _post(client, rc, tag="FEST00001")
    client.post(RECEIVE + "/undo", json={"client_request_id": _rid(), "unit_id": first["unit_id"]})
    assert _post(client, rc, tag="FEST00001")["ok"] is True


RETIRED_TAG = "FEST00001 belongs to a retired asset. Ask a lead."


def _retire(unit_id):
    set_condition(db.session.get(InvUnit, unit_id), "RETIRED")
    db.session.commit()


def test_a_retired_assets_tag_is_refused_and_creates_nothing(client, rc):
    first = _post(client, rc, tag="FEST00001")
    _retire(first["unit_id"])
    assert _post(client, rc, tag="FEST00001") == {"ok": False, "message": RETIRED_TAG}
    assert client.post(CHECK, json={"tag": "fest00001"}).get_json() == \
        {"ok": False, "message": RETIRED_TAG}
    assert InvUnit.query.count() == 1


def test_a_tag_received_again_after_an_undo_then_retired_is_refused(client, rc):
    first = _post(client, rc, tag="FEST00001")
    _undo(client, first["unit_id"])
    second = _post(client, rc, tag="FEST00001")
    _retire(second["unit_id"])
    assert _post(client, rc, tag="FEST00001") == {"ok": False, "message": RETIRED_TAG}


def test_an_undone_receipt_brought_back_then_retired_keeps_its_tag(client, rc):
    first = _post(client, rc, tag="FEST00001")
    _undo(client, first["unit_id"])
    unit = db.session.get(InvUnit, first["unit_id"])
    set_condition(unit, "IN_SERVICE")
    db.session.commit()
    _retire(first["unit_id"])
    assert _post(client, rc, tag="FEST00001") == {"ok": False, "message": RETIRED_TAG}


def test_a_tag_a_lead_moved_off_a_live_asset_is_free(client, rc):
    first = _post(client, rc, tag="FEST00001")
    unit = db.session.get(InvUnit, first["unit_id"])
    replace_number(unit, "MAGFEST_TAG", "FEST00002", Actor(user_id="test:invadmin"))
    db.session.commit()
    assert _post(client, rc, tag="FEST00001")["ok"] is True


def test_the_same_code_in_both_steps_is_refused(client, rc):
    r = _post(client, rc, tag="ABC123", serial="abc123")
    assert r["ok"] is False and InvUnit.query.count() == 0


def test_a_tag_no_label_can_print_is_refused(client, rc):
    r = _post(client, rc, tag="T" * 21)
    assert r == {"ok": False, "message": "This asset tag is too long or has characters a label cannot print."}
    assert InvUnit.query.count() == 0 and InvPrintJob.query.count() == 0


def test_a_counted_item_is_refused(client, rc):
    r = _post(client, rc, item_id=rc.pens.id, serial="S1")
    assert r["ok"] is False and "counted stock" in r["message"]
    assert InvUnit.query.count() == 0


def test_a_scan_retry_creates_one_unit_and_one_job(client, rc):
    body = {"client_request_id": "same", "item_id": rc.laptop.id, "tag": "FEST00001"}
    a = client.post(RECEIVE, json=body).get_json()
    b = client.post(RECEIVE, json=body).get_json()
    assert a == b and a["ok"] is True
    assert InvUnit.query.count() == 1 and InvPrintJob.query.count() == 1


def test_receiving_never_changes_a_total(client, rc):
    db.session.add(InvItemTotal(item_id=rc.laptop.id, quantity=200))
    db.session.commit()
    r = _post(client, rc, tag="FEST00001")
    client.post(RECEIVE + "/undo", json={"client_request_id": _rid(), "unit_id": r["unit_id"]})
    assert InvItemTotal.query.one().quantity == 200 and InvStock.query.count() == 0


def test_undo_retires_the_unit_and_the_number_is_not_reused(client, rc):
    a = _post(client, rc, serial="S1")
    undone = client.post(RECEIVE + "/undo",
                         json={"client_request_id": _rid(), "unit_id": a["unit_id"]}).get_json()
    assert undone["ok"] is True and undone["message"] == "Label cancelled."
    assert InvPrintJob.query.one().status == "CANCELLED"
    unit = db.session.get(InvUnit, a["unit_id"])
    assert unit.condition == "RETIRED"
    assert all(i.retired_at for i in unit.identifiers)
    assert InvMovement.query.filter_by(unit_id=a["unit_id"]).count() == 1
    assert _post(client, rc, serial="S2")["code"] != a["code"]


def test_undo_after_the_label_was_collected_says_to_throw_it_away(client, rc):
    a = _post(client, rc, tag="FEST00001")
    InvPrintJob.query.one().status = "CLAIMED"
    db.session.commit()
    r = client.post(RECEIVE + "/undo", json={"client_request_id": _rid(),
                                             "unit_id": a["unit_id"]}).get_json()
    assert r["ok"] is True and r["message"] == "Throw that label away."
    assert InvPrintJob.query.one().status == "CLAIMED"


def _undo(client, unit_id):
    return client.post(RECEIVE + "/undo",
                       json={"client_request_id": _rid(), "unit_id": unit_id}).get_json()


def test_undo_cancels_every_queued_label_for_the_unit(client, rc):
    a = _post(client, rc, tag="FEST00001")
    client.post(RECEIVE + "/reprint", json={"client_request_id": _rid(), "unit_id": a["unit_id"]})
    assert InvPrintJob.query.filter_by(status="QUEUED").count() == 2
    r = _undo(client, a["unit_id"])
    assert r["ok"] is True and r["message"] == "Label cancelled."
    assert InvPrintJob.query.filter_by(status="QUEUED").count() == 0


@pytest.mark.parametrize("state", ["CLAIMED", "SENT", "FAILED"])
def test_undo_says_throw_it_away_when_the_original_was_collected(client, rc, state):
    a = _post(client, rc, tag="FEST00001")
    InvPrintJob.query.one().status = state
    db.session.commit()
    client.post(RECEIVE + "/reprint", json={"client_request_id": _rid(), "unit_id": a["unit_id"]})
    r = _undo(client, a["unit_id"])
    assert r["ok"] is True and r["message"] == "Throw that label away."
    assert InvPrintJob.query.filter_by(status="QUEUED").count() == 0


def test_a_serial_over_the_label_limit_is_refused(client, rc):
    ok = _post(client, rc, serial="S" * 64)
    assert ok["ok"] is True
    r = _post(client, rc, serial="S" * 65)
    assert r["ok"] is False and "64" in r["message"]
    assert InvUnit.query.count() == 1


def test_the_loser_of_a_tag_race_gets_the_already_received_answer(client, rc, monkeypatch):
    first = _post(client, rc, tag="FEST00001")
    # The loser passed the pre-checks before the winner committed.
    monkeypatch.setattr("app.inventory.receive.check_tag", lambda tag: None)
    r = _post(client, rc, tag="FEST00001")
    assert r["ok"] is False and r["already"]["unit_id"] == first["unit_id"]
    assert InvUnit.query.count() == 1 and InvPrintJob.query.count() == 1


CHECK = RECEIVE + "/check-tag"


def test_check_tag_accepts_a_free_printable_tag_and_creates_nothing(client, rc):
    r = client.post(CHECK, json={"tag": "FEST00001"}).get_json()
    assert r == {"ok": True}
    assert InvUnit.query.count() == 0 and InvPrintJob.query.count() == 0


def test_check_tag_refuses_unprintable_label_shaped_and_held_tags(client, rc):
    assert client.post(CHECK, json={"tag": "T" * 21}).get_json()["message"] == \
        "This asset tag is too long or has characters a label cannot print."
    print_codes("A001")
    db.session.commit()
    shaped = client.post(CHECK, json={"tag": "A001"}).get_json()
    assert shaped["ok"] is False and "tap Skip" in shaped["message"]
    first = _post(client, rc, tag="FEST00001")
    held = client.post(CHECK, json={"tag": "fest00001"}).get_json()
    assert held["ok"] is False and held["already"]["unit_id"] == first["unit_id"]
    assert client.post(CHECK, json={"tag": ""}).get_json()["ok"] is False
    assert client.post(CHECK, json={"tag": 5}).get_json()["ok"] is False


def test_receive_and_check_tag_agree_on_a_label_shaped_tag(client, rc):
    print_codes("A001")
    db.session.commit()
    check = client.post(CHECK, json={"tag": "A001"}).get_json()
    assert _post(client, rc, tag="A001")["message"] == check["message"]


RECEIVE_ROUTES = [
    (RECEIVE + "/items", {"q": ""}),
    (RECEIVE + "/location", {"code": "C001"}),
    (CHECK, {"tag": "FEST00001"}),
    (RECEIVE, {"client_request_id": "g-1", "item_id": 1, "tag": "FEST00001"}),
    (RECEIVE + "/undo", {"client_request_id": "g-2", "unit_id": 1}),
    (RECEIVE + "/reprint", {"client_request_id": "g-3", "unit_id": 1}),
]


def test_receive_routes_refuse_a_print_device(client, inv):
    _printer()
    enrolled_client(client, station_code="PRINT")
    for path, body in RECEIVE_ROUTES:
        assert client.post(path, json=body).status_code == 403, path


def test_receive_routes_need_json(client, rc):
    for path, body in RECEIVE_ROUTES:
        assert client.post(path, data=body).status_code == 415, path


def test_receive_routes_are_csrf_exempt_with_csrf_on(app, client, rc):
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        statuses = [client.post(path, json=body).status_code for path, body in RECEIVE_ROUTES]
    finally:
        app.config["WTF_CSRF_ENABLED"] = False
    assert statuses == [200] * len(RECEIVE_ROUTES)


def test_undo_applies_only_to_the_last_unit_and_only_once(client, rc):
    a = _post(client, rc, tag="FEST00001")
    b = _post(client, rc, tag="FEST00002")
    refused = client.post(RECEIVE + "/undo", json={"client_request_id": _rid(),
                                                   "unit_id": a["unit_id"]}).get_json()
    assert refused["ok"] is False
    ok = client.post(RECEIVE + "/undo", json={"client_request_id": _rid(),
                                              "unit_id": b["unit_id"]}).get_json()
    assert ok["ok"] is True
    again = client.post(RECEIVE + "/undo", json={"client_request_id": _rid(),
                                                 "unit_id": a["unit_id"]}).get_json()
    assert again["ok"] is False
    assert db.session.get(InvUnit, a["unit_id"]).condition == "IN_SERVICE"


def test_undo_refuses_a_unit_from_another_shift(client, rc):
    a = _post(client, rc, tag="FEST00001")
    device = InvDevice.query.filter_by(station_code="RECEIVE").one()
    start_shift(device, "test:invadmin")
    db.session.commit()
    r = client.post(RECEIVE + "/undo", json={"client_request_id": _rid(),
                                             "unit_id": a["unit_id"]}).get_json()
    assert r["ok"] is False and db.session.get(InvUnit, a["unit_id"]).condition == "IN_SERVICE"


def test_receive_works_with_the_print_station_down(client, inv):
    _printer(seen=False)
    start_shift(enrolled_client(client, station_code="RECEIVE"), "test:operator")
    db.session.commit()
    r = _post(client, inv, tag="FEST00001")
    assert r["ok"] is True and r["station_seen"] is False and r["waiting"] == 1
    assert InvUnit.query.count() == 1


def test_a_missing_printer_route_refuses_the_whole_receive(client, inv):
    start_shift(enrolled_client(client, station_code="RECEIVE"), "test:operator")
    db.session.commit()
    r = _post(client, inv, serial="S1")
    assert r["ok"] is False and "No printer" in r["message"]
    assert InvUnit.query.count() == 0 and InvPrintJob.query.count() == 0


def test_a_receive_without_a_name_is_refused(client, inv):
    _printer()
    enrolled_client(client, station_code="RECEIVE")
    r = _post(client, inv, tag="FEST00001")
    assert r["ok"] is False and r["need_name"] is True and InvUnit.query.count() == 0


def test_an_active_container_sets_the_location(client, rc):
    c = make_container(rc, "C001")
    db.session.commit()
    r = _post(client, rc, tag="FEST00001", container_code="c001")
    assert db.session.get(InvUnit, r["unit_id"]).current_container_id == c.id


def test_a_location_that_is_not_an_active_container_is_refused(client, rc):
    make_container(rc, "C001").is_active = False
    db.session.commit()
    first = _post(client, rc, tag="FEST00001")
    assert _post(client, rc, tag="FEST00002", container_code="C001")["ok"] is False
    assert _post(client, rc, tag="FEST00003", container_code="FEST00001")["ok"] is False
    assert _post(client, rc, tag="FEST00004", container_code="nothing")["ok"] is False
    assert InvUnit.query.count() == 1 and first["ok"]


def test_the_location_check_answers_for_setup(client, rc):
    make_container(rc, "C001", name="Dock")
    db.session.commit()
    ok = client.post(RECEIVE + "/location", json={"code": "C001"}).get_json()
    assert ok["ok"] is True and ok["code"] == "C001"
    bad = client.post(RECEIVE + "/location", json={"code": "zzz"}).get_json()
    assert bad["ok"] is False


def test_item_search_lists_active_serialized_items_only(client, rc):
    rc.wap.is_active = False
    for i in range(25):
        db.session.add(SupplyItem(category_id=rc.category.id, item_name=f"Lap {i:02d}",
                                  unit="each", is_serialized=True))
    db.session.commit()
    r = client.post(RECEIVE + "/items", json={"q": "lap"}).get_json()
    assert r["ok"] and len(r["items"]) == 20
    assert all(i["name"].lower().count("lap") for i in r["items"])
    names = [i["name"] for i in client.post(RECEIVE + "/items", json={"q": ""}).get_json()["items"]]
    assert "Blue Pen" not in names and "Wireless Access Point" not in names


def test_reprint_queues_a_new_job_with_the_same_fields_and_date(client, rc):
    a = _post(client, rc, tag="FEST00001", serial="S1")
    first = InvPrintJob.query.one()
    first.printed_date = datetime(2026, 1, 2).date()
    db.session.commit()
    body = {"client_request_id": "rp-1", "unit_id": a["unit_id"]}
    r = client.post(RECEIVE + "/reprint", json=body).get_json()
    again = client.post(RECEIVE + "/reprint", json=body).get_json()
    assert r["ok"] and r == again and InvPrintJob.query.count() == 2
    job = db.session.get(InvPrintJob, r["job_id"])
    assert job.fields == first.fields and job.printed_date == first.printed_date
    assert job.code == a["code"] and job.source == "SCAN"


def test_reprint_refuses_a_retired_unit(client, rc):
    a = _post(client, rc, tag="FEST00001")
    client.post(RECEIVE + "/undo", json={"client_request_id": _rid(), "unit_id": a["unit_id"]})
    r = client.post(RECEIVE + "/reprint", json={"client_request_id": _rid(),
                                                "unit_id": a["unit_id"]}).get_json()
    assert r["ok"] is False


def test_the_page_needs_the_receive_station_and_a_shift(client, inv):
    enrolled_client(client, station_code="RECEIVE")
    assert client.get("/inv/scan/receive").status_code == 302
    assert "/scan/who" in client.get("/inv/scan/receive").headers["Location"]
    device = InvDevice.query.one()
    start_shift(device, "test:operator")
    db.session.commit()
    assert client.get("/inv/scan/").headers["Location"].endswith("/inv/scan/receive")
    page = client.get("/inv/scan/receive")
    assert page.status_code == 200 and b"station_receive.js" in page.data
    device.station_code = "LOOKUP"
    db.session.commit()
    assert client.get("/inv/scan/receive").status_code == 302


FLOW_SCRIPT = r"""
const r = require(process.env.RECEIVE_JS);
const scan = require(process.env.SCAN_JS);
const assert = require('assert');
let l = r.createLoop('BOTH');
assert.equal(l.prompt(), 'Scan the ASSET TAG');
assert.deepEqual(l.scan('FEST1'), {kind: 'hold'});
assert.equal(l.scan('fest1').kind, 'refuse');
assert.equal(l.prompt(), 'Scan the SERIAL');
assert.equal(l.scan('S'.repeat(65)).kind, 'refuse');
assert.equal(l.prompt(), 'Scan the SERIAL');
assert.deepEqual(l.scan('S'.repeat(64)).kind, 'submit');
l.reset(); l.skip();
assert.deepEqual(l.skip(), {kind: 'submit', payload: {tag: null, serial: null}});
assert.deepEqual(r.createLoop('SERIAL').scan('S2'),
                 {kind: 'submit', payload: {tag: null, serial: 'S2'}});
assert.deepEqual(r.progress(38, 200), {text: '38 of 200', over: false});
assert.deepEqual(r.progress(38, null), {text: '38 done', over: false});
assert.equal(r.progress(205, 200).over, true);
assert.equal(scan.printerWaiting({station_seen: false, waiting: 1}), true);
assert.equal(scan.printerWaiting({station_seen: true, waiting: 6}), true);
assert.equal(scan.printerWaiting({station_seen: true, waiting: 5}), false);
console.log('flow ok');
"""

# Loads the whole page script against a stub document and shell, and drives a Skip submit.
PAGE_SCRIPT = r"""
const assert = require('assert');
function Node(tag) {
  this.tag = tag; this.children = []; this.className = ''; this.style = {};
  this.handlers = {}; this._text = ''; this.disabled = false;
}
Node.prototype = {
  get textContent() { return this._text; },
  set textContent(v) { this._text = v; if (v === '') { this.children = []; } },
  appendChild(c) { this.children.push(c); return c; },
  addEventListener(t, f) { this.handlers[t] = f; },
  setAttribute() {}, focus() {}
};
function all(n, out) { out.push(n); n.children.forEach((c) => all(c, out)); return out; }
function texts(n) { return all(n, []).map((x) => x._text); }
function find(n, label) { return all(n, []).find((x) => x.tag === 'button' && x._text === label); }
const panel = new Node('div');
const nodes = {panel: panel, 'scan-input': new Node('input')};
globalThis.document = {
  currentScript: {dataset: {itemsUrl: '/items', checkTagUrl: '/check', receiveUrl: '/receive',
                            locationUrl: '/loc', undoUrl: '/undo', reprintUrl: '/reprint'}},
  getElementById: (id) => nodes[id],
  createElement: (t) => new Node(t)
};
const writes = [];
const reads = [];
let onScan;
const subjects = [];
globalThis.InvScan = {
  start: (cfg) => { onScan = cfg.onScan; },
  setFlagSubject: (subject) => subjects.push(subject),
  messages: {offline: 'offline'},
  printerWaiting: () => false,
  feedback() {}, showMessage() {}, numberPad() {},
  askText: (label, cb) => cb('lap'),
  choose: (opts, pick) => pick(opts[0].value),
  read: (path, body) => {
    reads.push([path, body]);
    if (path === '/items') { return Promise.resolve({ok: true, items: [{id: 1, name: 'Laptop'}]}); }
    return Promise.resolve({ok: true});
  },
  write: (path, body) => new Promise((resolve) => writes.push({path, body, resolve}))
};
require(process.env.RECEIVE_JS);
const tick = () => new Promise((r) => setTimeout(r, 0));
(async () => {
  find(panel, 'Choose item').handlers.click();
  await tick();
  find(panel, 'Start scanning').handlers.click();
  await onScan('T1');
  await tick();
  find(panel, 'Skip serial').handlers.click();
  await tick();
  assert.equal(writes.length, 1, 'skip submitted one unit');
  const during = onScan('T2');
  await tick();
  assert.equal(writes.length, 1, 'a scan during the submit makes no second submit');
  writes[0].resolve({ok: true, unit_id: 1, code: 'A001', station_seen: true, waiting: 0});
  await during;
  assert.equal(writes.length, 1);
  assert.deepEqual(subjects[subjects.length - 1], {unitId: 1, label: 'A001'}, 'Flag offers the unit just received');
  assert.ok(texts(panel).includes('Asset tag: T2 ✓'), 'the scan is held for the next unit');
  assert.ok(reads.some((x) => x[0] === '/check' && x[1].tag === 'T2'));
  find(panel, 'Change setup').handlers.click();
  assert.strictEqual(subjects[subjects.length - 1], null, 'setup offers nothing to flag');
  console.log('page ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""

# Drives the rental side of the page on the same stub document and shell.
RENTAL_SCRIPT = PAGE_SCRIPT.split("require(process.env.RECEIVE_JS);\nconst tick")[0] + r"""
Object.assign(document.currentScript.dataset, {
  rentalLinesUrl: '/lines', rentalCheckUrl: '/rcheck', rentalReceiveUrl: '/rreceive'});
const line = (id, mode) => ({id: id, vendor: 'Vendor A', reference: '1234', item: 'Radio',
                             model: 'Model R', received: 38, expected: 40, scan_mode: mode});
let lines = [line(1, 'TAG')];
let check = {ok: true};
const messages = [];
InvScan.showMessage = (text) => messages.push(text);
InvScan.write = (path, body, id) => new Promise((resolve) => writes.push({path, body, id, resolve}));
let ids = 0;
InvScan.requestId = () => 'id-' + (++ids);
const forgotten = [];
InvScan.forgetScan = (code) => forgotten.push(code);
InvScan.read = (path, body) => {
  reads.push([path, body]);
  return Promise.resolve(path === '/lines' ? {ok: true, lines: lines} : check);
};
require(process.env.RECEIVE_JS);
const tick = () => new Promise((r) => setTimeout(r, 0));
const has = (text) => texts(panel).some((x) => x.includes(text));
const tap = async (label) => { const b = find(panel, label); assert.ok(b, 'button ' + label); b.handlers.click(); await tick(); };
const answer = (extra) => Object.assign({ok: true, unit_id: 7, code: 'R001', tag: null, serial: null,
                                         received: 39, expected: 40, shared: false, label: null}, extra);
(async () => {
  assert.ok(has('Receive owned assets'), 'owned is the default');
  await tap('Rental');
  assert.ok(!find(panel, 'Choose item') && !has('Target count') && !has('Scan for each asset'));
  assert.ok(has("Where it's going"));
  await tap('Start scanning');
  assert.equal(messages[messages.length - 1], 'Choose a rental first.');
  lines = [];
  await tap('Choose rental');
  assert.ok(messages[messages.length - 1].startsWith('No open rentals.'));
  lines = [line(1, 'TAG')];
  await tap('Choose rental');
  assert.ok(has('Vendor A, order 1234') && has('Radio, Model R') && has('38 of 40'));

  await tap('Start scanning');
  assert.ok(has('Scan the VENDOR TAG') && find(panel, 'Skip vendor tag'));
  let p = onScan('0001234'); await tick();
  assert.equal(writes[0].path, '/rreceive');
  assert.deepEqual(writes[0].body, {line_id: 1, tag: '0001234', serial: null,
                                    container_code: null, print_label: false});
  writes[0].resolve(answer({tag: '0001234', shared: true}));
  await p;
  assert.ok(has('39 of 40') && has('Last: R001, 0001234'));
  assert.ok(has('Another asset has this number too. Print a label.'));
  assert.ok(find(panel, 'Print label') && !find(panel, 'Reprint last') && !has('sent to printer'));

  p = onScan('0001235'); await tick();
  writes[1].resolve(answer({unit_id: 8, code: 'R002', tag: '0001235', received: 41}));
  await p;
  assert.ok(has('41 of 40') && has('more than expected'));

  await tap('Undo last');
  assert.deepEqual([writes[2].path, writes[2].body.unit_id], ['/undo', 8]);
  writes[2].resolve({ok: true, received: 40, message: ''}); await tick();
  assert.ok(has('40 of 40') && has('R002 undone.'));
  assert.deepEqual(forgotten, ['0001235'], 'an undone tag can be scanned again at once');

  await tap('Skip vendor tag');
  assert.equal(writes.length, 3, 'nothing is sent for a piece with no number');
  assert.ok(has('No tag or serial. It needs a label.'));
  await tap('Go back');
  assert.ok(has('Scan the VENDOR TAG'));
  await tap('Skip vendor tag');
  await tap('Receive and print label');
  assert.equal(writes[3].body.print_label, true);
  writes[3].resolve(answer({code: 'R003', label: {station_seen: true, waiting: 0}})); await tick();
  assert.ok(has('R003 sent to printer') && has('Scan the VENDOR TAG'));

  await tap('Skip vendor tag');
  p = onScan('0001236'); await tick();
  assert.deepEqual([writes[4].body.tag, writes[4].body.print_label], ['0001236', false],
                   'a scan on the label screen starts the next piece');
  writes[4].resolve({ok: false, message: 'Already received',
                     already: {code: 'R009', unit_id: 9, item_name: 'Radio'}});
  await p;
  assert.ok(has('Already received') && find(panel, 'Print label') && find(panel, 'Keep scanning'));
  await tap('Print label');
  assert.deepEqual([writes[5].path, writes[5].body.unit_id], ['/reprint', 9]);
  writes[5].resolve({ok: true, code: 'R009', station_seen: true, waiting: 0}); await tick();

  await tap('Change setup');
  lines = [line(2, 'BOTH')];
  await tap('Vendor A, order 1234: Radio, Model R');
  await tap('Start scanning');
  await onScan('LT-1');
  assert.deepEqual(reads[reads.length - 1], ['/rcheck', {line_id: 2, step: 'tag', code: 'LT-1'}]);
  assert.ok(has('Vendor tag: LT-1') && has('Scan the SERIAL') && writes.length === 6);
  p = onScan('SER-1'); await tick();
  assert.deepEqual([writes[6].body.line_id, writes[6].body.tag, writes[6].body.serial],
                   [2, 'LT-1', 'SER-1']);
  writes[6].resolve(answer({code: 'R010', tag: 'LT-1', serial: 'SER-1'})); await p;
  assert.ok(has('Last: R010, LT-1, SER-1'));
  await tap('Change setup');
  lines = [Object.assign(line(2, 'BOTH'), {received: 39})];
  await tap('Vendor A, order 1234: Radio, Model R');
  await tap('Undo last');
  writes[7].resolve({ok: true, received: 38, message: ''}); await tick();
  assert.ok(has('38 of 40'), 'undo updates the count after the same rental is chosen again');
  await tap('Start scanning');
  check = {ok: false, message: 'Already received', already: {code: 'R010', unit_id: 10}};
  await onScan('LT-1');
  assert.ok(has('Already received') && writes.length === 8);
  // A refused serial keeps the tag, so only the serial is scanned again.
  await tap('Keep scanning');
  check = {ok: true};
  await onScan('LT-2');
  p = onScan('SER-2'); await tick();
  await tap('Change setup');
  assert.ok(has('Vendor tag: LT-2'), 'setup stays shut while a save is on its way');
  assert.equal(messages[messages.length - 1], 'Still saving. Try again in a moment.');
  writes[8].resolve({ok: false, message: 'refused'}); await p;
  assert.ok(has('Vendor tag: LT-2') && has('Scan the SERIAL'));
  await tap('Skip serial');
  assert.deepEqual([writes[9].body.tag, writes[9].body.serial], ['LT-2', null]);
  writes[9].resolve(answer({code: 'R011', tag: 'LT-2'})); await tick();
  assert.ok(has('Scan the VENDOR TAG'));

  // Cancel after a lost reply: the next tap repeats the same request, even after Go back.
  await tap('Skip vendor tag'); await tap('Skip serial');
  await tap('Receive and print label');
  writes[10].resolve({ok: false, cancelled: true, message: 'Not saved.'}); await tick();
  await tap('Go back'); await tap('Skip vendor tag'); await tap('Skip serial');
  await tap('Receive and print label');
  assert.ok(writes[10].id && writes[11].id === writes[10].id);
  writes[11].resolve(answer({code: 'R012', label: {station_seen: true, waiting: 0}})); await tick();
  await tap('Skip vendor tag'); await tap('Skip serial');
  await tap('Receive and print label');
  assert.notEqual(writes[12].id, writes[11].id, 'the next piece is a new request');
  writes[12].resolve(answer({code: 'R013', label: {station_seen: true, waiting: 0}})); await tick();

  await tap('Skip vendor tag'); await tap('Skip serial');
  check = {ok: false, message: 'refused'};
  await onScan('BAD');
  assert.ok(!find(panel, 'Receive and print label') && has('Scan the VENDOR TAG'));
  console.log('rental ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""

STATIC = os.path.join(os.path.dirname(__file__), "..", "..", "app", "static", "inventory")


def _node(tmp_path, script, name, **env):
    path = tmp_path / name
    path.write_text(script)
    return subprocess.run(["node", str(path)], capture_output=True, text=True,
                          env={**os.environ, **env})


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_receive_flow_logic_under_node(tmp_path):
    """Runs the pure step and progress logic under node; it does not drive a browser."""
    result = _node(tmp_path, FLOW_SCRIPT, "flow_check.js",
                   RECEIVE_JS=os.path.abspath(os.path.join(STATIC, "station_receive.js")),
                   SCAN_JS=os.path.abspath(os.path.join(STATIC, "scan.js")))
    assert result.returncode == 0, result.stderr
    assert "flow ok" in result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_scan_during_a_skip_submit_waits_for_the_next_unit(tmp_path):
    """Runs the page script on a stub DOM under node; it does not drive a browser."""
    result = _node(tmp_path, PAGE_SCRIPT, "page_check.js",
                   RECEIVE_JS=os.path.abspath(os.path.join(STATIC, "station_receive.js")))
    assert result.returncode == 0, result.stderr
    assert "page ok" in result.stdout


def test_receive_gives_a_tagged_asset_an_a_number_too(client, rc):
    from app.inventory.labels import lookup
    r = _post(client, rc, tag="FEST00031", serial="S31")
    code = r["code"]
    assert code[0] == "A" and len(code) == 4
    unit = db.session.get(InvUnit, r["unit_id"])
    assert {i.kind for i in unit.identifiers} == {"FESTOPS_LABEL", "MAGFEST_TAG", "SERIAL"}
    assert lookup(code).entity_id == unit.id
    assert InvPrintJob.query.one().code == code


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_rental_flow_on_the_receive_page(tmp_path):
    """Runs the page script on a stub DOM under node; it does not drive a browser."""
    result = _node(tmp_path, RENTAL_SCRIPT, "rental_check.js",
                   RECEIVE_JS=os.path.abspath(os.path.join(STATIC, "station_receive.js")))
    assert result.returncode == 0, result.stderr
    assert "rental ok" in result.stdout
