"""A department's LensRentals boxes, shown beside its pick and never counted in it."""
import pytest
from sqlalchemy import event as sa_event

from app import db
from app.inventory import lensrentals as lr
from app.inventory.ledger import Actor
from app.inventory.lr_manifest import Manifest, ManifestBox
from app.inventory.pick_scan import order_payload, pick_finish, pick_scan
from app.inventory.picking import pick_for, pick_overview, printer_only_pick_for
from tests.inventory.helpers import login, make_container, supply_order, techops_line

PICKER = Actor(user_id="test:operator")
LINE = "LensRentals 1234567: 1 of 2 boxes here"


def _boxes(alloc, dept, order="1234567", event=None, start=1):
    made = lr.apply_upload(Manifest(order, tuple(
        ManifestBox(n, "", "UPS", f"1Z999AA1000000{start + n:04d}") for n in (1, 2))),
        (event or alloc.event).id, dept.id, "test:invadmin")
    lr.receive_box(made.boxes[0].tracking, PICKER)
    db.session.commit()


def _page(client, url="/inv/picking"):
    login(client, "test:operator")
    return client.get(url).get_data(as_text=True)


def test_the_list_shows_boxes_before_a_pick_starts(client, alloc, inv):
    supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    supply_order(alloc, alloc.beta, [(inv.pens, 5)])
    _boxes(alloc, alloc.alpha)
    _boxes(alloc, alloc.beta, order="222", event=alloc.other_event, start=100)
    page = _page(client)
    assert page.count(LINE) == 1 and "LensRentals 222" not in page


def test_the_pick_page_and_the_scanner_show_them(client, alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    other = pick_for(supply_order(alloc, alloc.beta, [(inv.pens, 5)]))
    _boxes(alloc, alloc.alpha)
    assert LINE in _page(client, f"/inv/picking/pick/{pick.id}")
    assert order_payload(pick)["lensrentals"] == [LINE]
    assert order_payload(other)["lensrentals"] == []


def test_a_printer_only_pick_shows_them(client, alloc, inv):
    techops_line(alloc, alloc.alpha, line_status="APPROVED")
    pick = printer_only_pick_for(alloc.event, alloc.alpha)
    _boxes(alloc, alloc.alpha)
    assert LINE in _page(client)
    assert order_payload(pick)["lensrentals"] == [LINE]


def test_boxes_never_change_a_pick(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    make_container(inv, "C01J", kind="BIN")
    pick_scan("C01J", pick.code, None, PICKER)
    before = [(r.state, r.short_lines, r.lines) for r in pick_overview(alloc.event)]
    payload = order_payload(pick)
    _boxes(alloc, alloc.alpha)
    assert [(r.state, r.short_lines, r.lines) for r in pick_overview(alloc.event)] == before
    after = order_payload(pick)
    assert {k: v for k, v in after.items() if k != "lensrentals"} == {
        k: v for k, v in payload.items() if k != "lensrentals"}
    short = pick_finish(pick.code, PICKER, confirm_empty=True)
    assert "LensRentals" not in str(short.get("short"))


@pytest.mark.parametrize("departments", [1, 2])
def test_the_list_reads_boxes_once_for_every_department(client, alloc, inv, departments):
    for n, dept in enumerate((alloc.alpha, alloc.beta)[:departments]):
        supply_order(alloc, dept, [(inv.pens, 5)])
        _boxes(alloc, dept, order=f"55{n}", start=n * 100)
    login(client, "test:operator")
    seen = []

    def count(conn, cursor, statement, *_):
        if "inv_lr_orders" in statement:
            seen.append(statement)
    sa_event.listen(db.engine, "before_cursor_execute", count)
    try:
        client.get("/inv/picking")
    finally:
        sa_event.remove(db.engine, "before_cursor_execute", count)
    assert len(seen) == 1
