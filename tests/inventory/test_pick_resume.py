"""A shared Pick scanner keeps its open order for the person who was picking it."""
import pytest

from app import db
from app.inventory.devices import enroll_device
from app.inventory.ledger import Actor
from app.inventory.pick_scan import pick_counted, pick_finish, pick_resume, pick_scan
from app.inventory.picking import pick_for
from app.inventory.shifts import start_shift
from app.models import InvDevice, InvPickTote
from tests.inventory.helpers import enrolled_client, make_container, supply_order

NOTHING = {"order": None, "tote": None, "message": None}


@pytest.fixture
def scanner(alloc, inv):
    """A Pick scanner, an open order with tote C-0050 active, picked by the operator."""
    device, _ = enroll_device("Scanner 1", "test:invadmin", station_code="PICK")
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    db.session.flush()
    picker = Actor(user_id="test:operator", device_id=device.id)
    pick_scan(pick.code, None, None, picker)
    pick_scan("C-0050", pick.code, None, picker)
    return device, order, pick, picker


def test_same_person_gets_the_open_order_back(scanner):
    device, _, pick, picker = scanner
    assert device.pick_id == pick.id and device.pick_user_id == "test:operator"
    answer = pick_resume(picker)
    assert answer["message"] == f"Back on {pick.code}. Destination Loc: C-0050."
    assert answer["tote"] == "C-0050" and answer["order"]["public_id"] == pick.code


def test_a_count_keeps_the_order_remembered(scanner):
    device, order, pick, picker = scanner
    device.pick_id = None
    pick_counted(pick.code, "C-0050", order.lines[0].id, 5, picker)
    assert device.pick_id == pick.id and device.pick_tote_id is not None


def test_another_person_is_told_what_is_open(scanner):
    device, _, pick, _ = scanner
    answer = pick_resume(Actor(user_id="test:invadmin", device_id=device.id))
    assert answer == {"order": None, "tote": None,
                      "message": f"{pick.code} is open. Scan its tote to continue."}
    assert device.pick_id == pick.id


def test_finish_forgets_the_open_order(scanner, sheet_route):
    device, order, pick, picker = scanner
    pick_counted(pick.code, "C-0050", order.lines[0].id, 40, picker)
    pick_finish(pick.code, picker)
    assert device.pick_id is None and pick_resume(picker) == NOTHING


def test_a_finish_question_keeps_the_open_order(scanner, sheet_route):
    device, _, pick, picker = scanner
    assert "confirm" in pick_finish(pick.code, picker)
    assert device.pick_id == pick.id


def test_an_order_finished_elsewhere_is_not_resumed(scanner, sheet_route):
    device, order, pick, picker = scanner
    pick_counted(pick.code, "C-0050", order.lines[0].id, 40, picker)
    pick_finish(pick.code, Actor(user_id="test:operator"))
    assert pick_resume(picker) == NOTHING and device.pick_id is None


def test_reopened_order_is_not_resumed(scanner):
    device, order, _, picker = scanner
    order.status = "SUBMITTED"
    db.session.flush()
    answer = pick_resume(picker)
    assert answer["order"] is None and device.pick_id is None


def test_removed_tote_resumes_without_tote(scanner):
    device, _, pick, picker = scanner
    db.session.delete(InvPickTote.query.one())
    db.session.flush()
    answer = pick_resume(picker)
    assert answer["tote"] is None and answer["message"] == f"Back on {pick.code}. Scan a tote."


def test_signed_in_operator_has_nothing_to_resume(scanner):
    assert pick_resume(Actor(user_id="test:operator")) == NOTHING


def test_resume_route_answers(client, alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    make_container(inv, "C-0050", kind="BIN")
    device = enrolled_client(client, station_code="PICK")
    start_shift(device, "test:operator")
    db.session.commit()
    for n, code in enumerate((pick.code, "C-0050")):
        client.post("/inv/scan/api/pick/scan", json={
            "client_request_id": f"rs-{n}", "code": code, "pick_code": pick.code,
            "tote_code": None})
    answer = client.post("/inv/scan/api/pick/resume",
                         json={"client_request_id": "rs-resume"}).get_json()
    assert answer["ok"] is True and answer["tote"] == "C-0050"
    assert answer["message"] == f"Back on {pick.code}. Destination Loc: C-0050."
    db.session.expire_all()
    assert db.session.get(InvDevice, device.id).pick_user_id == "test:operator"
