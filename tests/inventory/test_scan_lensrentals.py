"""Scanner routes that receive LensRentals boxes by their shipping label."""
import pytest

from app import db
from app.inventory import lensrentals as lr
from app.inventory.lr_manifest import Manifest, ManifestBox, Piece
from app.inventory.shifts import end_shift, start_shift
from app.models import Department, EventCycle, InvLrBox, InvUnit
from app.models.constants import INV_SHIFT_END_ENDED
from tests.inventory.helpers import enrolled_client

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
