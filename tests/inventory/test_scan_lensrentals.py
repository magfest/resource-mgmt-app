"""Scanner routes that receive LensRentals boxes by their shipping label."""
import os
import shutil

import pytest

from app import db
from app.inventory import lensrentals as lr
from app.inventory.lr_manifest import Manifest, ManifestBox, Piece
from app.inventory.shifts import end_shift, start_shift
from app.models import Department, EventCycle, InvLrBox, InvUnit
from app.models.constants import INV_SHIFT_END_ENDED
from tests.inventory.helpers import enrolled_client
from tests.inventory.test_receive import PAGE_SCRIPT, STATIC, _node

BOXES = "/inv/scan/api/lensrentals"
A, B, FEDEX = "1Z999AA10000000001", "1Z999AA10000000002", "999900000001"
_n = [0]


@pytest.fixture
def device(client, inv):
    """A signed-in Receive scanner, with one order of three boxes for Arcade."""
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    arcade = Department(code="ARCADE", name="Arcade")
    db.session.add_all([event, arcade])
    db.session.flush()
    lr.apply_upload(Manifest("1234567", (
        ManifestBox(1, "9x9x9", "UPS", A, (Piece("Lens", "S000001", 0),)),
        ManifestBox(2, "9x9x9", "UPS", B), ManifestBox(3, "9x9x9", "FedEx", FEDEX))),
        event.id, arcade.id, "test:invadmin")
    device = enrolled_client(client, station_code="RECEIVE")
    start_shift(device, "test:operator")
    db.session.commit()
    return device


def _post(client, path, **body):
    _n[0] += 1
    return client.post(BOXES + path,
                       json={"client_request_id": f"box-{_n[0]}", **body}).get_json()


def _box(tracking=A):
    db.session.expire_all()
    return InvLrBox.query.filter_by(tracking=tracking).one()


def test_a_shipping_label_receives_its_box(client, device):
    r = _post(client, "/receive", code=A)
    assert r == {"ok": True, "box_id": _box().id, "department": "Arcade",
                 "order_number": "1234567", "box_number": 1, "received": 1, "total": 3}
    box = _box()
    assert box.received_by_user_id == "test:operator" and box.received_shift_id
    assert _post(client, "/receive", code="9622001900000000000000" + FEDEX)["box_number"] == 3
    assert InvUnit.query.count() == 0


def test_a_request_sent_twice_gets_the_first_answer(client, device):
    first = _post(client, "/receive", code=A, client_request_id="same")
    assert _post(client, "/receive", code=A, client_request_id="same") == first


def test_a_repeat_scan_says_whose_box_it_is(client, device):
    _post(client, "/receive", code=A)
    r = _post(client, "/receive", code=A)
    assert r["ok"] is False and r["message"] == "Already received"
    assert (r["already"]["department"], r["already"]["box_number"], r["already"]["received"]) == (
        "Arcade", 1, 1)


@pytest.mark.parametrize("code", ["1Z999AA10000000099", "S000001", "", None, 5, ["x"]])
def test_an_unknown_label_saves_nothing(client, device, code):
    r = _post(client, "/receive", code=code)
    assert r["ok"] is False and r["message"]
    assert InvLrBox.query.filter(InvLrBox.received_at.isnot(None)).count() == 0


def test_undo_then_scan_again(client, device):
    box_id = _post(client, "/receive", code=A)["box_id"]
    r = _post(client, "/undo", box_id=box_id)
    assert (r["ok"], r["received"], r["total"]) == (True, 0, 3) and _box().received_at is None
    assert _post(client, "/receive", code=A)["received"] == 1


def test_undo_refuses_another_shifts_box_and_bad_ids(client, device):
    box_id = _post(client, "/receive", code=A)["box_id"]
    end_shift(device, INV_SHIFT_END_ENDED)
    start_shift(device, "test:operator")
    db.session.commit()
    r = _post(client, "/undo", box_id=box_id)
    assert r["ok"] is False and "someone else" in r["message"] and _box().received_at
    for bad in (None, "x", 999, True):
        assert _post(client, "/undo", box_id=bad)["ok"] is False


def test_a_scanner_with_nobody_signed_in_is_asked_to_sign_in(client, device):
    _post(client, "/receive", code=A)
    end_shift(device, INV_SHIFT_END_ENDED)
    db.session.commit()
    r = _post(client, "/receive", code=B)
    assert r["ok"] is False and r["need_name"] is True and _box(B).received_at is None


def test_the_station_page_knows_the_routes(client, device):
    page = client.get("/inv/scan/receive").get_data(as_text=True)
    assert f'data-lr-receive-url="{BOXES}/receive"' in page
    assert f'data-lr-undo-url="{BOXES}/undo"' in page


# Drives the LensRentals side of the page on the Receive tests' stub document and shell.
BOX_SCRIPT = PAGE_SCRIPT.split("(async () => {")[0].replace("require(process.env.RECEIVE_JS);", r"""
Object.assign(document.currentScript.dataset, {lrReceiveUrl: '/box', lrUndoUrl: '/unbox'});
const forgotten = [];
InvScan.forgetScan = (code) => forgotten.push(code);
require(process.env.RECEIVE_JS);""") + r"""
const has = (text) => texts(panel).some((x) => x.includes(text));
const tap = async (label) => { const b = find(panel, label); assert.ok(b, 'button ' + label); b.handlers.click(); await tick(); };
const box = (n, received) => ({ok: true, box_id: n, box_number: n, order_number: '1234567',
                               department: 'Arcade', received: received, total: 9});
(async () => {
  await tap('Choose item'); await tap('Start scanning');
  await onScan('T1');
  let p = onScan('S1'); await tick();
  writes[0].resolve({ok: true, unit_id: 1, code: 'A001', station_seen: true, waiting: 0}); await p;
  await tap('Change setup'); await tap('LensRentals'); await tap('Start scanning');
  p = onScan('NOPE'); await tick();
  writes[1].resolve({ok: false, message: 'Not on a LensRentals order.'}); await p;
  assert.ok(find(panel, 'Undo A001') && !find(panel, 'Undo last') && !find(panel, 'Reprint last'),
            'the box screen names the asset its Undo would take back');

  p = onScan('BOX3'); await tick();
  writes[2].resolve(box(3, 1)); await p;
  assert.ok(has('Box 3 of 9') && has('1 of 9 here'));
  // Undo is tapped while the next box is still being saved.
  p = onScan('BOX4'); await tick();
  await tap('Undo box 3, order 1234567');
  assert.deepEqual([writes[4].path, writes[4].body.box_id], ['/unbox', 3]);
  writes[3].resolve(box(4, 2)); await p;
  writes[4].resolve(box(3, 1)); await tick();
  assert.ok(has('Undone: box 3, order 1234567.') && !has('Undone: box 4'));
  assert.ok(has('Box 4 of 9') && has('1 of 9 here'), 'the newer box stays up with the new count');
  assert.deepEqual(forgotten, ['BOX3'], 'only the undone label can be scanned again at once');
  await tap('Undo box 4, order 1234567');
  assert.equal(writes[5].body.box_id, 4, 'the newer box can still be undone');
  writes[5].resolve(box(4, 0)); await tick();
  assert.ok(has('Undone: box 4') && has('Scan the SHIPPING LABEL') && !has('Box 4 of 9'));

  // The same overlap on the asset side.
  await tap('Change setup'); await tap('Owned'); await tap('Start scanning');
  await onScan('T5'); p = onScan('S5'); await tick();
  writes[6].resolve({ok: true, unit_id: 5, code: 'A005', station_seen: true, waiting: 0}); await p;
  await onScan('T6'); p = onScan('S6'); await tick();
  await tap('Undo last');
  assert.equal(writes[8].body.unit_id, 5);
  writes[7].resolve({ok: true, unit_id: 6, code: 'A006', station_seen: true, waiting: 0}); await p;
  writes[8].resolve({ok: true, message: ''}); await tick();
  assert.ok(has('A005 undone.') && !has('A006 undone.'));
  await tap('Undo last');
  assert.equal(writes[9].body.unit_id, 6);
  console.log('boxes ok');
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_undo_takes_back_the_box_its_button_named(tmp_path):
    """Runs the page script on a stub DOM under node; it does not drive a browser."""
    result = _node(tmp_path, BOX_SCRIPT, "box_check.js",
                   RECEIVE_JS=os.path.abspath(os.path.join(STATIC, "station_receive.js")))
    assert result.returncode == 0, result.stderr
    assert "boxes ok" in result.stdout
