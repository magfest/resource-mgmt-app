"""Pick station JSON routes: scan, counted quantity, and Finish picking."""
from datetime import datetime, timedelta

import pytest

from app import db
from app.inventory.picking import pick_for
from app.inventory.shifts import start_shift
from app.models import InvDevice, InvPick, InvPickEntry, InvPickTote, InvShift
from tests.inventory.helpers import (
    enrolled_client, make_container, station_polling, supply_order,
)

BASE = "/inv/scan/api/pick/"
SCAN, COUNT, FINISH = BASE + "scan", BASE + "count", BASE + "finish"
NOT_PICK = "This scanner is not set up for picking."
_n = [0]


def _rid():
    _n[0] += 1
    return f"pk-{_n[0]}"


@pytest.fixture
def pk(client, alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    device = enrolled_client(client, station_code="PICK")
    start_shift(device, "test:operator")
    db.session.commit()
    return pick


def _post(client, url, **body):
    return client.post(url, json={"client_request_id": _rid(), **body}).get_json()


def test_scan_and_count_record_the_shift(client, pk):
    tote = _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    assert tote["ok"] is True and tote["tote"] == "C-0050"
    line_id = pk.work_item.lines[0].id
    answer = _post(client, COUNT, pick_code=pk.code, tote_code="C-0050",
                   work_line_id=line_id, quantity=40)
    assert answer["ok"] is True and answer["order"]["lines"][0]["picked"] == 40
    assert answer["undo_name"] == "40 Blue Pen"
    entry = InvPickEntry.query.one()
    assert entry.shift_id is not None and entry.device_id == InvDevice.query.one().id


def test_other_station_is_refused(client, alloc, inv):
    device = enrolled_client(client, station_code="COUNT")
    start_shift(device, "test:operator")
    db.session.commit()
    bodies = {SCAN: {"code": "C-0050", "pick_code": None, "tote_code": None},
              COUNT: {"pick_code": "X", "tote_code": "C-0050", "work_line_id": 1, "quantity": 1},
              FINISH: {"pick_code": "X"}}
    for url, body in bodies.items():
        answer = _post(client, url, **body)
        assert answer["ok"] is False and answer["message"] == NOT_PICK, url


def test_repeat_request_writes_once(client, pk):
    _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    body = {"client_request_id": "pk-same", "pick_code": pk.code, "tote_code": "C-0050",
            "work_line_id": pk.work_item.lines[0].id, "quantity": 10}
    first, again = (client.post(COUNT, json=body).get_json() for _ in range(2))
    assert first == again and first["ok"] is True
    assert InvPickEntry.query.count() == 1


def test_scan_after_shift_ends_needs_sign_in(client, pk):
    shift = InvShift.query.one()
    shift.last_activity_at = datetime.utcnow() - timedelta(minutes=16)
    db.session.commit()
    answer = _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    assert answer["ok"] is False and answer.get("need_name") is True
    assert InvPickTote.query.count() == 0


def test_finish_reports_the_state_and_closes_the_order(client, pk, sheet_route):
    station_polling(sheet_route)
    db.session.commit()
    _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    _post(client, COUNT, pick_code=pk.code, tote_code="C-0050",
          work_line_id=pk.work_item.lines[0].id, quantity=30)
    answer = _post(client, FINISH, pick_code=pk.code)
    assert answer["ok"] is True and answer["state"] == "PARTIAL"
    assert answer["message"] == "1 line short. 1 tote label printing." and answer["warn"] is True
    assert answer["short"] == [{"words": "Blue Pen", "short": 10}]
    assert pk.finished_at is not None


def test_finish_with_nothing_picked_asks_first(client, pk, sheet_route):
    _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    answer = _post(client, FINISH, pick_code=pk.code)
    assert answer["ok"] is True and answer["confirm"] == "Nothing picked. Finish anyway?"
    assert answer["order"]["public_id"] == pk.code
    assert pk.finished_at is None


def test_confirmed_finish_repeat_writes_once(client, pk, sheet_route):
    _post(client, SCAN, code="C-0050", pick_code=pk.code, tote_code=None)
    body = {"client_request_id": "pk-fin", "pick_code": pk.code, "confirm_empty": True}
    first = client.post(FINISH, json=body).get_json()
    finished_at = InvPick.query.one().finished_at
    again = client.post(FINISH, json=body).get_json()
    assert first == again and first["ok"] is True and first["labels"] == 0
    db.session.expire_all()
    assert finished_at is not None and InvPick.query.one().finished_at == finished_at


def test_finish_with_no_order_open_is_refused(client, pk):
    answer = _post(client, FINISH, pick_code=None)
    assert answer["ok"] is False and answer["message"] == "Scan an order first."
