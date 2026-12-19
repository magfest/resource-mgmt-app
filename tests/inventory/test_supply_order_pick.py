"""The Supply order page: TechOps printers, pick state, and the kickoff reprint."""
from app import db
from app.models import (
    DepartmentMembership, DepartmentMembershipWorkTypeAccess, InvPrintJob, WorkTypeConfig,
)
from app.models.constants import ROUTING_STRATEGY_CATEGORY
from tests.inventory.helpers import login, supply_order, techops_line
from tests.inventory.test_deployment_report import make_room

SECTION = "From your TechOps request"
REPRINT = "Reprint kickoff label"


def _setup(alloc, inv, kind="PRIMARY"):
    db.session.add(WorkTypeConfig(
        work_type_id=alloc.supply.id, url_slug="supply", public_id_prefix="SUP",
        line_detail_type="supply", routing_strategy=ROUTING_STRATEGY_CATEGORY,
        supports_supplementary=False, supports_fixed_costs=False, uses_dispatch=False,
        has_admin_final=True, uses_review_sessions=False, item_singular="Supply Order",
        item_plural="Supply Orders", line_singular="Item", line_plural="Items"))
    room = make_room("Room 301", "R301", dept=alloc.alpha, event=alloc.event)
    techops_line(alloc, alloc.alpha, line_status="APPROVED", space=room)
    techops_line(alloc, alloc.alpha, line_status="PENDING", space=room)
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 4)], kind=kind)
    db.session.commit()
    return order


def _page(client, alloc, order):
    url = f"/{alloc.event.code}/{alloc.alpha.code}/supply/order/{order.public_id}"
    response = client.get(url)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_admin_sees_printers_pick_state_and_reprint(client, alloc, inv):
    order = _setup(alloc, inv)
    login(client, "test:supplyadmin")
    page = _page(client, alloc, order)
    assert SECTION in page and "Printer · Room 301" in page
    assert page.count("Printer · Room 301") == 1, "only the approved printer"
    assert "Pick: No pick" in page and REPRINT in page


def test_department_sees_printers_without_pick_state(client, alloc, inv):
    order = _setup(alloc, inv)
    member = DepartmentMembership(user_id="test:nobody", department_id=alloc.alpha.id,
                                  event_cycle_id=alloc.event.id)
    db.session.add(member)
    db.session.flush()
    db.session.add(DepartmentMembershipWorkTypeAccess(
        department_membership_id=member.id, work_type_id=alloc.supply.id, can_view=True))
    db.session.commit()
    login(client, "test:nobody")
    page = _page(client, alloc, order)
    assert SECTION in page and "Printer · Room 301" in page
    assert "Pick:" not in page and REPRINT not in page


def test_supplementary_order_has_no_printer_section(client, alloc, inv):
    order = _setup(alloc, inv, kind="SUPPLEMENTARY")
    login(client, "test:supplyadmin")
    assert SECTION not in _page(client, alloc, order)


def test_reprint_from_the_order_page_returns_there(client, alloc, inv, sheet_route):
    order = _setup(alloc, inv)
    login(client, "test:supplyadmin")
    response = client.post(f"/inv/picking/{order.id}/reprint",
                           data={"page_token": "abc123", "from_order": "1"})
    assert response.status_code == 302
    assert response.location.endswith(
        f"/{alloc.event.code}/{alloc.alpha.code}/supply/order/{order.public_id}")
    assert InvPrintJob.query.filter_by(code=order.public_id).count() == 1
