"""The Picking page: order states, kickoff printing, and the shopping list."""
from app import db
from app.inventory.ledger import Actor
from app.inventory.pick_scan import pick_counted, pick_scan
from app.inventory.picking import PICK_IN_PROGRESS, PICK_PARTIAL, pick_for, pick_overview, shopping_list
from app.inventory.pick_labels import finish_pick
from app.models import InvPrintJob
from tests.inventory.helpers import login, make_asset, make_container, supply_order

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
    _started(alloc, inv, alloc.alpha, "C-0050", [(inv.pens, 40)], counted=15)
    supply_order(alloc, alloc.beta, [(inv.pens, 5)])
    db.session.commit()
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    for text in ("Picking", "TST27-ALPHA-SUP-1", "TST27-BETA-SUP-1", "C-0050",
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


def test_shopping_list_includes_in_progress_and_partial_only(alloc, inv, sheet_route):
    _started(alloc, inv, alloc.alpha, "C-0050", [(inv.pens, 40), (inv.laptop, 2)], counted=15)
    _, partial = _started(alloc, inv, alloc.beta, "C-0051", [(inv.pens, 10)], counted=4)
    finish_pick(partial, PICKER)
    complete_order, complete = _started(alloc, inv, alloc.alpha, "C-0052", [(inv.pens, 3)],
                                        counted=3)
    finish_pick(complete, PICKER)
    supply_order(alloc, alloc.beta, [(inv.pens, 100)])  # not started
    make_asset(inv.laptop, "U-00001")
    overview = pick_overview(alloc.event)
    assert sorted(row.state for row in overview) == [
        "COMPLETE", PICK_IN_PROGRESS, "NO_PICK", PICK_PARTIAL]
    assert [(item.item_name, short) for item, short in shopping_list(overview)] == [
        ("Blue Pen", 31), ("Laptop", 2)]
