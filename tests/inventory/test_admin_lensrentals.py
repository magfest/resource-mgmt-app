"""The LensRentals pages: upload, preview, save, and fixing an order by hand."""
import io
import re
from html import unescape

import pytest

from app import db
from app.inventory import lensrentals as lr
from app.inventory.ledger import Actor
from app.inventory.lr_manifest import UNKNOWN_LAYOUT, parse_manifest, to_json
from app.models import Department, EventCycle, InvLrBox, InvLrOrder
from app.routes.inventory import admin_lensrentals
from tests.inventory.helpers import login
from tests.inventory.lr_pages import box_row, page, piece_row

LR = "/inv/admin/lensrentals"
SAM = Actor(user_id="test:operator")
A, B, C = "1Z999AA10000000001", "1Z999AA10000000002", "1Z999AA10000000003"
TWO_BOXES = page(box_row(1, A), piece_row("Case - Hard", "S000001", 0),
                 piece_row("Lens - 50mm", "S000002", 1), box_row(2, B))


@pytest.fixture
def org(inv):
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    arcade = Department(code="ARCADE", name="Arcade")
    studio = Department(code="STUDIO", name="Studio")
    db.session.add_all([event, arcade, studio])
    db.session.commit()
    inv.event, inv.arcade, inv.studio = event, arcade, studio
    return inv


@pytest.fixture
def order(org):
    made = lr.apply_upload(parse_manifest(TWO_BOXES), org.event.id, org.arcade.id, "test:invadmin")
    db.session.commit()
    return made


def _body(response):
    return response.get_data(as_text=True).split("<h1", 1)[-1]


def _text(response):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", _body(response))).split())


def _preview(client, html, filename="manifest.html"):
    data = {"file": (io.BytesIO(html.encode()), filename)} if html is not None else {}
    return client.post(f"{LR}/preview", data=data, content_type="multipart/form-data",
                       follow_redirects=True)


def _carried(response):
    return unescape(re.search(r'name="manifest" value="([^"]*)"', _body(response))[1])


def test_upload_preview_then_save(client, org):
    login(client, "test:invadmin")
    r = _preview(client, TWO_BOXES)
    text = _text(r)
    assert "1234567" in text and "2 boxes, 2 pieces" in text and "Lens - 50mm" in text
    assert InvLrOrder.query.count() == 0, "a preview saves nothing"
    html = r.get_data(as_text=True)
    assert "someone@example.com" not in html and "secret-token" not in html
    r = client.post(f"{LR}/save", data={"manifest": _carried(r), "event_cycle_id": org.event.id,
                                        "department_id": org.arcade.id})
    order = InvLrOrder.query.one()
    assert r.location.endswith(f"{LR}/{order.id}")
    text = _text(client.get(r.location))
    assert "Arcade" in text and "0 of 2 boxes here" in text and "Not here yet" in text
    assert A in text and "S000002" in text
    assert "0 of 2 boxes here" in _text(client.get(LR))


def test_saving_without_a_department_keeps_the_preview(client, org):
    login(client, "test:invadmin")
    carried = _carried(_preview(client, TWO_BOXES))
    r = client.post(f"{LR}/save", data={"manifest": carried, "event_cycle_id": org.event.id},
                    follow_redirects=True)
    assert "Pick a department." in r.get_data(as_text=True)
    assert _carried(r) == carried and InvLrOrder.query.count() == 0


def test_a_newer_page_says_what_changes_and_keeps_the_department(client, org, order):
    lr.receive_box(B, SAM)
    lr.add_box(order, 9, "1Z999AA10000000009", None)
    db.session.commit()
    login(client, "test:invadmin")
    r = _preview(client, page(box_row(1, A), box_row(3, C)))
    text = _text(r)
    assert "Arcade" in text and 'name="department_id"' not in _body(r)
    assert f"New Box 3: {C}" in text
    assert f"Removed Box 9: 1Z999AA10000000009" in text
    assert f"Not on this page, kept because it is here Box 2: {B}" in text
    client.post(f"{LR}/save", data={"manifest": _carried(r)})
    text = _text(client.get(f"{LR}/{order.id}"))
    assert "1 of 3 boxes here" in text and "Not on the latest page" in text


@pytest.mark.parametrize("html,message", [
    (None, "Choose the saved page first."),
    ("<html><h1>Sign in</h1></html>", "This is not a LensRentals shipping manifest."),
    ("x" * 1_000_001, "The file is larger than 1 MB."),
])
def test_a_bad_upload_says_why(client, org, html, message):
    login(client, "test:invadmin")
    assert message in _preview(client, html).get_data(as_text=True)


PRIVATE = "invented-session-token"


def _page_with_token():
    return page(box_row(1, "1Z999AA10000000001")) + f"<script>{PRIVATE}</script>"


def test_an_unexpected_reading_error_keeps_the_page_out_of_the_log(
        client, org, monkeypatch, caplog):
    def broken(html):
        raise ValueError(html)

    monkeypatch.setattr(admin_lensrentals, "parse_manifest", broken)
    login(client, "test:invadmin")
    assert UNKNOWN_LAYOUT in _preview(client, _page_with_token()).get_data(as_text=True)
    record = next(r for r in caplog.records if "LensRentals" in r.getMessage())
    assert record.levelname == "ERROR" and "ValueError" in record.getMessage()
    assert not record.exc_info
    assert PRIVATE not in caplog.text


def test_a_preview_crash_does_not_hold_the_page(client, org, monkeypatch):
    """Crash reports include each function's local variables."""
    def broken(manifest):
        raise ValueError("broken")

    monkeypatch.setattr(lr, "plan_upload", broken)
    login(client, "test:invadmin")
    with pytest.raises(ValueError, match="broken") as caught:
        _preview(client, _page_with_token())
    frames = [entry.frame for entry in caught.traceback
              if str(entry.path).endswith("admin_lensrentals.py")
              and "routes" in str(entry.path)]
    assert frames
    assert not any(PRIVATE in repr(frame.f_locals) for frame in frames)


@pytest.mark.parametrize("carried", ["", "{", '{"order": "1", "boxes": [[1]]}'])
def test_a_changed_preview_field_is_refused(client, org, carried):
    login(client, "test:invadmin")
    r = client.post(f"{LR}/save", data={"manifest": carried, "event_cycle_id": org.event.id,
                                        "department_id": org.arcade.id}, follow_redirects=True)
    assert r.status_code == 200 and "Upload the page again." in r.get_data(as_text=True)
    assert InvLrOrder.query.count() == 0


def test_page_text_is_shown_as_text(client, org):
    login(client, "test:invadmin")
    r = _preview(client, page(box_row(1, A), piece_row("&lt;b&gt;x&lt;/b&gt;", "S1", 0)))
    assert "<b>x</b>" not in r.get_data(as_text=True) and "<b>x</b>" in _text(r)
    client.post(f"{LR}/save", data={"manifest": _carried(r), "event_cycle_id": org.event.id,
                                    "department_id": org.arcade.id})
    html = client.get(f"{LR}/{InvLrOrder.query.one().id}").get_data(as_text=True)
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html


def test_operators_only_look_and_others_see_nothing(client, org, order):
    login(client, "test:operator")
    for url in (LR, f"{LR}/{order.id}", f"{LR}/{order.id}/boxes"):
        r = client.get(url)
        assert r.status_code == 200 and 'method="post"' not in _body(r) and "Mark as" not in _body(r)
    assert client.get(f"{LR}/{order.id}/gear.csv").status_code == 200
    box = order.boxes[0]
    posts = [LR, f"{LR}/preview", f"{LR}/save", f"{LR}/{order.id}/edit", f"{LR}/{order.id}/delete",
             f"{LR}/{order.id}/mark", f"{LR}/{order.id}/boxes", f"{LR}/boxes/{box.id}/edit",
             f"{LR}/boxes/{box.id}/delete"]
    for url in posts:
        assert client.post(url, data={}).status_code == 403, url
    login(client, "test:nobody")
    for url in (LR, f"{LR}/{order.id}", f"{LR}/{order.id}/boxes", f"{LR}/{order.id}/gear.csv"):
        assert client.get(url).status_code == 403


def test_an_admin_types_an_order_and_boxes_by_hand(client, org):
    login(client, "test:invadmin")
    client.post(LR, data={"event_cycle_id": org.event.id, "department_id": org.studio.id,
                          "order_number": "7654321", "notes": "Call first"})
    order = InvLrOrder.query.one()
    url = f"{LR}/{order.id}"
    client.post(f"{url}/boxes", data={"box_number": "1", "tracking": "9999 0000 0001",
                                      "notes": "Two lenses"})
    box = InvLrBox.query.one()
    text = _text(client.get(url))
    assert "Studio" in text and "Call first" in text and "999900000001" in text
    assert "Two lenses" in text
    client.post(f"{LR}/boxes/{box.id}/edit", data={"box_number": "2", "tracking": A, "notes": ""})
    assert (box.box_number, box.tracking, box.notes) == (2, A, None)
    r = client.post(f"{url}/boxes", data={"box_number": "", "tracking": B}, follow_redirects=True)
    assert "Enter the box number." in r.get_data(as_text=True)
    client.post(f"{LR}/boxes/{box.id}/delete")
    assert InvLrBox.query.count() == 0


def test_marking_a_box_by_hand(client, org, order):
    login(client, "test:invadmin")
    url, box = f"{LR}/{order.id}", order.boxes[0]
    client.post(f"{url}/mark", data={"here": box.id})
    text = _text(client.get(url))
    assert box.received_at and "1 of 2 boxes here" in text and "by Invadmin" in text
    client.post(f"{url}/mark", data={"not_here": box.id})
    assert box.received_at is None
    other = lr.create_order(org.event.id, org.studio.id, "222", None, "x")
    db.session.commit()
    assert client.post(f"{LR}/{other.id}/mark", data={"here": box.id}).status_code == 404


def test_moving_and_deleting_an_order(client, org, order):
    login(client, "test:invadmin")
    url = f"{LR}/{order.id}"
    lr.receive_box(A, SAM)
    db.session.commit()
    client.post(f"{url}/edit", data={"event_cycle_id": org.event.id,
                                     "department_id": org.studio.id, "notes": "Moved"})
    assert (order.department_id, order.notes) == (org.studio.id, "Moved")
    r = client.post(f"{url}/delete", follow_redirects=True)
    assert "cannot be deleted" in r.get_data(as_text=True) and InvLrOrder.query.count() == 1
    lr.set_received(order.boxes[0], False, SAM)
    db.session.commit()
    assert client.post(f"{url}/delete").location.endswith(LR)
    assert InvLrOrder.query.count() == 0


def test_the_gear_csv(client, org, order):
    login(client, "test:operator")
    r = client.get(f"{LR}/{order.id}/gear.csv")
    lines = r.get_data(as_text=True).splitlines()
    assert r.mimetype == "text/csv" and "lensrentals-1234567.csv" in r.headers["Content-Disposition"]
    assert lines[0] == "Order,Box,Tracking,Box received,Level,Item,Number"
    assert lines[1] == f"1234567,1,{A},,0,Case - Hard,S000001" and len(lines) == 4


def test_the_home_page_links_here(client, org):
    login(client, "test:operator")
    assert f'href="{LR}"' in client.get("/inv/").get_data(as_text=True)
