"""Picking page extras: the pool check, items with no barcode, and picked more than ordered."""
from app import db
from app.inventory.ledger import Actor
from app.inventory.pick_scan import pick_counted, pick_scan
from app.inventory.picking import (
    NoBarcodeRow, no_barcode_items, pick_for, pick_overview, pool_check,
)
from app.models import InvPrintJob, InvStock, SupplyItem, SupplyOrderLineDetail
from app.models.constants import INV_JOB_ITEM
from tests.inventory.helpers import (
    login, make_asset, make_container, route_printer, supply_order,
)

PICKER = Actor(user_id="test:operator")


def _item(inv, name, **kw):
    item = SupplyItem(category_id=inv.category.id, item_name=name, unit="each", **kw)
    db.session.add(item)
    db.session.flush()
    return item


def test_pool_check_compares_waiting_with_on_hand(alloc, inv):
    boards = _item(inv, "Whiteboard", pick_at_pickup=True)
    ipads = _item(inv, "iPad", pick_at_pickup=True, is_serialized=True)
    shelf = make_container(inv, "C018", kind="BIN")
    db.session.add(InvStock(item_id=boards.id, container_id=shelf.id, quantity=4))
    for n in range(3):
        make_asset(ipads, f"A{n:03d}")
    make_asset(ipads, "A009", condition="REPAIR")
    supply_order(alloc, alloc.alpha, [(boards, 3), (inv.pens, 10)])
    supply_order(alloc, alloc.beta, [(boards, 2), (ipads, 2)])
    supply_order(alloc, alloc.beta, [(boards, 50)], status="SUBMITTED", kind="SUPPLEMENTARY")
    rows = pool_check(pick_overview(alloc.event))
    assert [(r.name, r.waiting, r.on_hand, r.short) for r in rows] == [
        ("iPad", 2, 3, False), ("Whiteboard", 5, 4, True)]


def test_items_with_no_barcode_on_open_orders(alloc, inv):
    inv.pens.barcode = None
    stamps = _item(inv, "Stamp", label_code="Q001")
    boards = _item(inv, "Whiteboard", pick_at_pickup=True)
    first = supply_order(alloc, alloc.alpha, [(inv.pens, 10), (stamps, 2), (boards, 1)])
    second = supply_order(alloc, alloc.beta, [(inv.pens, 5), (inv.laptop, 1)])
    supply_order(alloc, alloc.beta, [(_item(inv, "Draft Only"), 1)], status="SUBMITTED",
                 kind="SUPPLEMENTARY")
    assert no_barcode_items(pick_overview(alloc.event)) == [
        NoBarcodeRow(inv.pens, (first.public_id, second.public_id), False),
        NoBarcodeRow(stamps, (first.public_id,), True)]


def _job(item, status):
    printer = route_printer(INV_JOB_ITEM)
    db.session.add(InvPrintJob(printer_id=printer.id, job_type=INV_JOB_ITEM, code=item.label_code,
                               fields={}, status=status, source="SCAN"))
    db.session.flush()


def test_numbered_item_without_a_sent_label_stays_listed(alloc, inv):
    inv.pens.label_code = "Q001"
    supply_order(alloc, alloc.alpha, [(inv.pens, 10)])
    _job(inv.pens, "QUEUED")
    assert [(r.item.item_name, r.numbered) for r in no_barcode_items(
        pick_overview(alloc.event))] == [("Blue Pen", True)]


def test_item_leaves_the_list_once_its_label_is_sent(alloc, inv):
    inv.pens.label_code = "Q001"
    supply_order(alloc, alloc.alpha, [(inv.pens, 10)])
    _job(inv.pens, "SENT")
    assert no_barcode_items(pick_overview(alloc.event)) == []


def test_no_q_label_list_ignores_maker_barcodes(alloc, inv):
    inv.pens.barcode = "012345678905"
    supply_order(alloc, alloc.alpha, [(inv.pens, 10)])
    assert [(r.item.item_name, r.numbered) for r in no_barcode_items(
        pick_overview(alloc.event))] == [("Blue Pen", False)]


def test_picked_more_than_ordered(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 10), (inv.laptop, 1)])
    pick = pick_for(order)
    make_container(inv, "C01J", kind="BIN")
    pick_scan("C01J", pick.code, None, PICKER)
    pick_counted(pick.code, "C01J", order.lines[0].id, 10, PICKER)
    make_asset(inv.laptop, "A001")
    pick_scan("A001", pick.code, "C01J", PICKER)
    assert pick_overview(alloc.event)[0].over_picked is False
    pens = db.session.get(SupplyOrderLineDetail, order.lines[0].id)
    pens.quantity_approved = 6
    db.session.flush()
    assert pick_overview(alloc.event)[0].over_picked is True
    pens.quantity_approved = 10
    db.session.get(SupplyOrderLineDetail, order.lines[1].id).removed_at = db.func.now()
    db.session.flush()
    assert pick_overview(alloc.event)[0].over_picked is True


def test_page_shows_the_extras(client, alloc, inv):
    inv.pens.barcode = None
    boards = _item(inv, "Whiteboard", pick_at_pickup=True)
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 10), (boards, 2)])
    pick = pick_for(order)
    make_container(inv, "C01J", kind="BIN")
    pick_scan("C01J", pick.code, None, PICKER)
    db.session.commit()
    login(client, "test:operator")
    page = client.get(f"/inv/picking?event={alloc.event.id}").get_data(as_text=True)
    assert "Pool check" in page and "Whiteboard" in page
    assert "Items with no Q label" in page and f"/inv/admin/items/{inv.pens.id}" in page
    assert "Picked more than ordered" not in page
