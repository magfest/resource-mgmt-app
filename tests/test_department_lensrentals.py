"""A department's LensRentals gear list: who can open it, and what it shows."""
import csv
import io
from types import SimpleNamespace

import pytest

from app import db
from app.inventory import lensrentals as lr
from app.inventory.ledger import Actor
from app.inventory.lr_manifest import Manifest, ManifestBox, Piece
from app.models import (
    Department, DepartmentMembership, DepartmentMembershipWorkTypeAccess, DivisionMembership,
    DivisionMembershipWorkTypeAccess, EventCycleDepartment, User,
)

HOME = "/TST2026/TESTDEPT/"
PAGE = HOME + "lensrentals"
CSV = HOME + "lensrentals.csv"


def _user(name):
    db.session.add(User(id=f"test:{name}", email=f"{name}@test.local", display_name=name,
                        is_active=True))
    db.session.flush()
    return f"test:{name}"


def _member(name, dept, cycle, work_type):
    membership = DepartmentMembership(user_id=_user(name), department_id=dept.id,
                                      event_cycle_id=cycle.id)
    db.session.add(membership)
    db.session.flush()
    if work_type:
        db.session.add(DepartmentMembershipWorkTypeAccess(
            department_membership_id=membership.id, work_type_id=work_type.id, can_view=True))


@pytest.fixture
def gear(seed_workflow_data):
    """One order of two boxes for the department, and one for another department."""
    s = seed_workflow_data
    dept, cycle, budget = s["department"], s["cycle"], s["work_type"]
    dept.division_id = s["division"].id
    other = Department(code="OTHER", name="Other Department", is_active=True)
    db.session.add(other)
    db.session.flush()
    _member("member", dept, cycle, budget)
    _member("noaccess", dept, cycle, None)
    _member("elsewhere", other, cycle, budget)
    _member("lastevent", dept, s["second_event_cycle"], budget)
    _user("stranger")
    division = DivisionMembership(user_id=_user("divhead"), division_id=s["division"].id,
                                  event_cycle_id=cycle.id, is_division_head=True)
    db.session.add(division)
    db.session.flush()
    db.session.add(DivisionMembershipWorkTypeAccess(
        division_membership_id=division.id, work_type_id=budget.id, can_view=True))
    order = lr.apply_upload(Manifest("1234567", (
        ManifestBox(1, "9x9x9", "UPS", "1Z999AA10000000001",
                    (Piece("Case <b>", "", 0), Piece("=Lens", "S000001", 1))),
        ManifestBox(2, "9x9x9", "UPS", "1Z999AA10000000002"))),
        cycle.id, dept.id, "test:admin")
    order.notes = "Office note"
    order.boxes[0].notes = "Box note"
    lr.receive_box("1Z999AA10000000001", Actor(user_id="test:admin"))
    lr.apply_upload(Manifest("7654321", (
        ManifestBox(1, "", "UPS", "1Z999AA10000000009", (Piece("Tripod", "S000009", 0),)),)),
        cycle.id, other.id, "test:admin")
    db.session.commit()
    return SimpleNamespace(order=order, dept=dept, other=other, cycle=cycle)


def _login(client, name):
    with client.session_transaction() as session:
        session["active_user_id"] = f"test:{name}"


def _text(client, url):
    response = client.get(url)
    assert response.status_code == 200, url
    return response.get_data(as_text=True)


def _rows(client, url=CSV):
    return list(csv.reader(io.StringIO(_text(client, url))))


@pytest.mark.parametrize("name", ["member", "divhead", "admin"])
def test_the_department_sees_its_card_list_and_csv(client, gear, name):
    _login(client, name)
    home = _text(client, HOME)
    assert "1 of 2 boxes here" in home and f'href="{PAGE}"' in home
    page = _text(client, PAGE)
    for text in ("LensRentals 1234567", "1Z999AA10000000001", "S000001", "Not here yet",
                 "Case &lt;b&gt;", "2 pieces", "No contents listed"):
        assert text in page, text
    rows = _rows(client)
    assert rows[0] == lr.GEAR_HEADER and len(rows) == 4


@pytest.mark.parametrize("name", ["noaccess", "elsewhere", "lastevent", "stranger"])
@pytest.mark.parametrize("url", [HOME, PAGE, CSV])
def test_nobody_else_can_open_any_of_them(client, gear, name, url):
    _login(client, name)
    assert client.get(url).status_code == 403


def test_a_signed_out_visitor_gets_nothing(client, gear):
    for url in (PAGE, CSV):
        response = client.get(url)
        assert response.status_code in (302, 401, 403)
        assert b"S000001" not in response.data


def test_a_department_turned_off_for_the_event_is_not_found(client, gear):
    db.session.add(EventCycleDepartment(event_cycle_id=gear.cycle.id, department_id=gear.dept.id,
                                        is_enabled=False))
    db.session.commit()
    _login(client, "member")
    assert [client.get(url).status_code for url in (HOME, PAGE, CSV)] == [404] * 3


def test_only_its_own_gear_and_no_staff_notes(client, gear):
    _login(client, "member")
    both = _text(client, PAGE) + _text(client, CSV)
    for text in ("7654321", "S000009", "Office note", "Box note"):
        assert text not in both, text


def test_the_csv_can_be_one_order_but_not_another_departments(client, gear):
    second = lr.create_order(gear.cycle.id, gear.dept.id, "222", None, "test:admin")
    lr.add_box(second, 1, "999900000001", None)
    db.session.commit()
    _login(client, "member")
    assert {row[0] for row in _rows(client)[1:]} == {"1234567", "222"}
    assert {row[0] for row in _rows(client, CSV + "?order=222")[1:]} == {"222"}
    assert "?order=222" in _text(client, PAGE)
    assert client.get(CSV + "?order=7654321").status_code == 404
    assert client.get(CSV + "?order=nope").status_code == 404


def test_csv_cells_cannot_run_as_formulas(client, gear):
    _login(client, "member")
    assert "'=Lens" in [row[5] for row in _rows(client)]


def test_no_order_means_no_card_and_a_plain_page(client, gear):
    gear.order.department_id = gear.other.id
    db.session.commit()
    _login(client, "member")
    assert "LensRentals" not in _text(client, HOME)
    assert "No LensRentals orders" in _text(client, PAGE)
    assert len(_rows(client)) == 1


def test_the_page_only_reads(client, gear):
    _login(client, "member")
    page = _text(client, PAGE)
    assert "Mark as" not in page and 'method="post" action="/inv' not in page
    assert client.post(PAGE).status_code == 405
