"""The Picking page: order states, kickoff printing, and the shopping list."""
from app import db
from app.inventory.ledger import Actor, add_stock, add_unit
from app.inventory.pick_scan import pick_counted, pick_scan
from app.inventory.picking import (
    PICK_IN_PROGRESS, PICK_PARTIAL, ShoppingRow, pick_for, pick_overview, shopping_lists,
)
from app.inventory.pick_labels import finish_pick
from app.models import InvPrintJob, InvStock, SupplyItem
from app.models.constants import INV_JOB_ITEM
from tests.inventory.helpers import (
    login, make_allocation, make_asset, make_container, route_printer, supply_order,
    techops_line,
)
from tests.inventory.test_deployment_report import make_room

PICKER = Actor(user_id="test:operator")
PAGE = "/inv/picking"
CHANGED = "The number changed. Check it and press again."


def _started(alloc, inv, dept, tote_code, lines, counted=0):
    """An order with a tote and `counted` of its first line picked."""
    order = supply_order(alloc, dept, lines)
    pick = pick_for(order)
    make_container(inv, tote_code, kind="BIN")
    pick_scan(tote_code, pick.code, None, PICKER)
    if counted:
        pick_counted(pick.code, tote_code, order.lines[0].id, counted, PICKER)
    return order, pick


def test_operator_sees_counts_orders_and_shopping_list(client, alloc, inv):
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 40)], counted=15)
    supply_order(alloc, alloc.beta, [(inv.pens, 5)])
    db.session.commit()
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    for text in ("Picking", "TST27-ALPHA-SUP-1", "TST27-BETA-SUP-1", "C01J",
                 "In progress", "No pick", "Blue Pen", "25"):
        assert text in page, text
    assert "Print 1 kickoff label" not in page, "only a Supply admin sees the print button"


def test_print_button_needs_a_supply_admin(client, alloc, inv):
    supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    db.session.commit()
    login(client, "test:operator")
    response = client.post(PAGE + "/print", data={"event_id": alloc.event.id, "count": "1"})
    assert response.status_code == 403 and InvPrintJob.query.count() == 0
    login(client, "test:supplyadmin")
    assert "Print 1 kickoff label" in client.get(PAGE).get_data(as_text=True)


def test_print_refuses_a_changed_count(client, alloc, inv, sheet_route):
    supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    db.session.commit()
    login(client, "test:supplyadmin")
    page = client.post(PAGE + "/print", data={"event_id": alloc.event.id, "count": "2"},
                       follow_redirects=True).get_data(as_text=True)
    assert CHANGED in page and InvPrintJob.query.count() == 0
    page = client.post(PAGE + "/print", data={"event_id": alloc.event.id, "count": "1"},
                       follow_redirects=True).get_data(as_text=True)
    assert "1 kickoff label queued." in page and InvPrintJob.query.count() == 1


def test_reprint_queues_one_label_per_page_load(client, alloc, inv, sheet_route):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    db.session.commit()
    login(client, "test:supplyadmin")
    url = f"{PAGE}/{order.id}/reprint"
    for _ in range(2):
        client.post(url, data={"page_token": "abc123"})
    client.post(url, data={"page_token": "def456"})
    assert InvPrintJob.query.count() == 2


def _stock(inv, item, quantity, approximate=False):
    shelf = make_container(inv, f"L-{item.id:04d}", kind="LOCATION")
    add_stock(item, shelf, quantity, PICKER)
    if approximate:
        InvStock.query.filter_by(item_id=item.id).one().is_approximate = True
    db.session.flush()


def _lists(alloc):
    return shopping_lists(pick_overview(alloc.event))


def test_shopping_counts_started_orders_only(alloc, inv, sheet_route):
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 40), (inv.laptop, 2)], counted=15)
    _, partial = _started(alloc, inv, alloc.beta, "C01K", [(inv.pens, 10)], counted=4)
    finish_pick(partial, PICKER)
    _, complete = _started(alloc, inv, alloc.alpha, "C01M", [(inv.pens, 3)], counted=3)
    finish_pick(complete, PICKER)
    supply_order(alloc, alloc.beta, [(inv.pens, 100)])  # not started
    make_asset(inv.laptop, "A001")
    overview = pick_overview(alloc.event)
    assert sorted(row.state for row in overview) == [
        "COMPLETE", PICK_IN_PROGRESS, "NO_PICK", PICK_PARTIAL]
    lists = shopping_lists(overview)
    assert lists.buy == [
        ShoppingRow("Blue Pen", 31, ("TST27-ALPHA-SUP-1", "TST27-BETA-SUP-1")),
        ShoppingRow("Laptop", 1, ("TST27-ALPHA-SUP-1",))]
    assert lists.not_picked == [ShoppingRow("Laptop", 1, ("TST27-ALPHA-SUP-1",))]
    assert lists.needs_reservation == []


def test_unscanned_line_with_stock_is_not_picked_yet(alloc, inv):
    _stock(inv, inv.pens, 50)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 40)])
    lists = _lists(alloc)
    assert lists.buy == [] and lists.not_picked == [
        ShoppingRow("Blue Pen", 40, ("TST27-ALPHA-SUP-1",))]


def test_short_stock_buys_only_the_gap(alloc, inv):
    _stock(inv, inv.pens, 3)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)])
    lists = _lists(alloc)
    assert [(r.what, r.quantity) for r in lists.buy] == [("Blue Pen", 7)]
    assert [(r.what, r.quantity) for r in lists.not_picked] == [("Blue Pen", 3)]


def test_picked_quantity_is_not_available_again(alloc, inv):
    _stock(inv, inv.pens, 10)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)], counted=4)
    _started(alloc, inv, alloc.beta, "C01K", [(inv.pens, 5)])
    lists = _lists(alloc)
    assert [(r.what, r.quantity) for r in lists.buy] == [("Blue Pen", 5)]
    assert [(r.what, r.quantity) for r in lists.not_picked] == [("Blue Pen", 6)]


def test_printer_line_without_reservation_needs_one(alloc, inv):
    room = make_room("Room 301", "R301", dept=alloc.alpha, event=alloc.event)
    techops_line(alloc, alloc.alpha, line_status="APPROVED", status="SUBMITTED", space=room)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 4)])
    lists = _lists(alloc)
    assert lists.needs_reservation == [ShoppingRow("Printer", 1, ("TST27-ALPHA-SUP-1",))]
    assert "Printer" not in [r.what for r in lists.buy + lists.not_picked]


def test_reserved_unpicked_asset_is_not_picked_yet(alloc, inv):
    order, _ = _started(alloc, inv, alloc.alpha, "C01J", [(alloc.tv, 3)])
    line = order.lines[0]
    make_allocation(make_asset(alloc.tv, "A001"), line)
    make_allocation(add_unit(alloc.tv, None, PICKER, [], name="Spare TV"), line)
    lists = _lists(alloc)
    assert lists.not_picked == [ShoppingRow("Test TV", 1, ("TST27-ALPHA-SUP-1",))]
    assert lists.needs_reservation == [ShoppingRow("Test TV", 1, ("TST27-ALPHA-SUP-1",))], (
        "the untagged reserved TV needs tagging, not a reservation")
    assert lists.buy == []


def test_approximate_stock_marks_the_row(alloc, inv):
    _stock(inv, inv.pens, 3, approximate=True)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)])
    lists = _lists(alloc)
    assert lists.buy[0].approximate and lists.not_picked[0].approximate


def test_page_puts_shopping_above_no_barcode(client, alloc, inv):
    _stock(inv, inv.pens, 3, approximate=True)
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)])
    db.session.commit()
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    order = [page.index(h) for h in ("<h2>Orders</h2>", "<h2>Shopping list</h2>",
                                     "<h2>Pool check</h2>",
                                     '<h2 id="no-barcode">Items with no Q label</h2>',
                                     "<h2>Printers with no order to ride on</h2>")]
    assert order == sorted(order)
    for text in ("Buy", "Started orders need more than the warehouse holds.", "about 7",
                 "Not picked yet", "On the shelf; nobody has picked it yet.",
                 "Needs a reservation", "Nothing to reserve.", "/inv/allocation"):
        assert text in page, text


def test_unprinted_order_says_print_label(client, alloc, inv, sheet_route):
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    printed = supply_order(alloc, alloc.beta, [(inv.pens, 4)])
    pick_for(printed).kickoff_printed_at = db.func.now()
    db.session.commit()
    login(client, "test:supplyadmin")
    page = client.get(PAGE).get_data(as_text=True)
    assert page.count(">Print label</button>") == 1
    assert page.count(">Reprint label</button>") == 1


def test_missing_kickoff_printer_names_it_and_links_printers(client, alloc, inv):
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get(PAGE).get_data(as_text=True)
    assert "No printer is set for kickoff, tote, item labels." in page
    assert 'href="/inv/admin/printers">Set them on Printers</a>' in page


def test_missing_printer_tells_a_supply_admin_who_to_ask(client, alloc, inv, sheet_route):
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    db.session.commit()
    login(client, "test:supplyadmin")
    page = client.get(PAGE).get_data(as_text=True)
    assert "No printer is set for item labels." in page
    assert "Ask an inventory admin to set them on Printers." in page
    assert "/inv/admin/printers" not in page


ITEM_LABELS = "/inv/picking/item-labels"


def _stamps(inv, label_code=None):
    stamps = SupplyItem(category_id=inv.category.id, item_name="Stamp", unit="each",
                        label_code=label_code)
    db.session.add(stamps)
    db.session.flush()
    return stamps


def _item_jobs():
    return sorted((j.code, j.status) for j in InvPrintJob.query.filter_by(job_type=INV_JOB_ITEM))


def test_bulk_print_numbers_and_queues_every_item(client, alloc, inv):
    route_printer(INV_JOB_ITEM)
    stamps = _stamps(inv, label_code="Q005")
    supply_order(alloc, alloc.alpha, [(inv.pens, 4), (stamps, 2)])
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get(PAGE).get_data(as_text=True)
    assert "Print labels for all 2" in page and "Label not printed" in page
    response = client.post(ITEM_LABELS, data={"event": alloc.event.id, "expected": 2,
                                              "page_token": "abc123"})
    assert response.headers["Location"].endswith("#no-barcode")
    code = db.session.get(SupplyItem, inv.pens.id).label_code
    assert code[0] == "Q" and len(code) == 4
    assert sorted(_item_jobs()) == sorted([(code, "QUEUED"), ("Q005", "QUEUED")])
    page = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "2 item labels queued. Each item leaves this list once its label prints." in page


def test_bulk_print_skips_items_already_queued(client, alloc, inv):
    printer = route_printer(INV_JOB_ITEM)
    stamps = _stamps(inv, label_code="Q005")
    inv.pens.label_code = "Q006"
    supply_order(alloc, alloc.alpha, [(inv.pens, 4), (stamps, 2)])
    db.session.add(InvPrintJob(printer_id=printer.id, job_type=INV_JOB_ITEM, code="Q005",
                               fields={}, status="CLAIMED", source="SCAN"))
    db.session.commit()
    login(client, "test:invadmin")
    client.post(ITEM_LABELS, data={"event": alloc.event.id, "expected": 2, "page_token": "t1"})
    assert _item_jobs() == [("Q005", "CLAIMED"), ("Q006", "QUEUED")]


def test_bulk_print_refuses_a_changed_count(client, alloc, inv):
    route_printer(INV_JOB_ITEM)
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    db.session.commit()
    login(client, "test:invadmin")
    response = client.post(ITEM_LABELS, data={"event": alloc.event.id, "expected": 3,
                                              "page_token": "t1"}, follow_redirects=True)
    assert CHANGED in response.get_data(as_text=True)
    assert db.session.get(SupplyItem, inv.pens.id).label_code is None and _item_jobs() == []


def test_bulk_print_needs_an_inventory_admin(client, alloc, inv):
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    db.session.commit()
    login(client, "test:supplyadmin")
    assert "Print labels for all" not in client.get(PAGE).get_data(as_text=True)
    assert client.post(ITEM_LABELS, data={"event": alloc.event.id, "expected": 1,
                                          "page_token": "t1"}).status_code == 403


def test_page_loads_with_printers_riding_on_a_main_order(client, alloc, inv):
    techops_line(alloc, alloc.alpha, line_status="APPROVED")
    supply_order(alloc, alloc.alpha, [(inv.pens, 4)])
    db.session.commit()
    login(client, "test:invadmin")
    response = client.get(PAGE)
    assert response.status_code == 200
    assert "Blue Pen" in response.get_data(as_text=True)


def test_wide_tables_turn_into_cards_on_a_phone(client, alloc, inv):
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)])
    db.session.commit()
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    assert '<table class="pick-table responsive-cards">' in page
    for label in ("Order", "Department", "Pickup", "State", "Short lines", "Totes"):
        assert f'<td data-label="{label}">' in page, label


def test_picking_pages_move_the_flash_to_the_anchor(client, alloc, inv):
    _started(alloc, inv, alloc.alpha, "C01J", [(inv.pens, 10)])
    db.session.commit()
    login(client, "test:operator")
    assert 'class="page-content" data-flash-at-anchor' in client.get(PAGE).get_data(as_text=True)
    other = client.get("/inv/admin/flags").get_data(as_text=True)
    assert 'class="page-content"' in other and "data-flash-at-anchor" not in other
