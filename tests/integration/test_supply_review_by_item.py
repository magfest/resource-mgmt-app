"""Supply review-by-item page: its queries and its route."""
from datetime import datetime, timezone

import re

import pytest

from app import db
from app.models import (
    Department,
    SupplyOrderDetail,
    User,
    UserRole,
    WorkItem,
    WorkLineReview,
    WorkPortfolio,
    REQUEST_KIND_PRIMARY,
    REVIEW_STAGE_ADMIN_FINAL,
    REVIEW_STAGE_APPROVAL_GROUP,
    ROLE_WORKTYPE_ADMIN,
)
from app.routes import UserContext
from app.routes.work.supply.review_by_item import (
    ItemOption,
    draft_line_count,
    group_by_department,
    item_options,
    item_rows,
    item_totals,
    next_waiting_item,
    pick_default_item,
    reviewer_scope,
)

from .supply_helpers import (
    add_line, login, seed_approval_group, seed_category, seed_item, seed_reviewer,
    seed_supply, set_pickup_details,
)

_counter = {"n": 0}


def _dept(code):
    dept = Department(code=code, name=f"{code} Crew", is_active=True)
    db.session.add(dept)
    db.session.commit()
    return dept


def _draft(wt, cycle, dept):
    portfolio = WorkPortfolio.query.filter_by(
        work_type_id=wt.id, event_cycle_id=cycle.id, department_id=dept.id).first()
    if portfolio is None:
        portfolio = WorkPortfolio(
            work_type_id=wt.id, event_cycle_id=cycle.id, department_id=dept.id,
            created_by_user_id="test:admin")
        db.session.add(portfolio)
        db.session.flush()
    _counter["n"] += 1
    work_item = WorkItem(
        portfolio_id=portfolio.id, request_kind=REQUEST_KIND_PRIMARY, status="DRAFT",
        public_id=f"{cycle.code}-{dept.code}-SUP-{_counter['n']}",
        created_by_user_id="test:admin")
    db.session.add(work_item)
    db.session.flush()
    db.session.add(SupplyOrderDetail(
        work_item_id=work_item.id, created_by_user_id="test:admin"))
    db.session.commit()
    return work_item


def _submitted(client, wt, cycle, dept, item, qty, notes=None, submit=True):
    """Build an order and submit it through the real route, so routing is set."""
    work_item = _draft(wt, cycle, dept)
    line = add_line(work_item, item, quantity=qty, notes=notes)
    set_pickup_details(work_item)
    if submit:
        login(client, "test:admin")
        resp = client.post(
            f"/{cycle.code}/{dept.code}/supply/order/{work_item.public_id}/submit")
        assert resp.status_code == 302
        db.session.refresh(work_item)
        assert work_item.status == "SUBMITTED"
    return work_item, line


def _finalize(work_item, qty):
    for line in work_item.lines:
        db.session.add(WorkLineReview(
            work_line_id=line.id, stage=REVIEW_STAGE_ADMIN_FINAL,
            status="APPROVED", created_by_user_id="test:admin"))
        line.supply_detail.quantity_approved = qty
    work_item.status = "FINALIZED"
    db.session.commit()


def _group_review(line, status, reviewed=None):
    review = WorkLineReview.query.filter_by(
        work_line_id=line.id, stage=REVIEW_STAGE_APPROVAL_GROUP).one()
    review.status = status
    line.supply_detail.quantity_reviewed = reviewed
    db.session.commit()


def _ctx(user_id, *, super_admin=False, groups=()):
    return UserContext(user_id=user_id, user=None, roles=(), is_super_admin=super_admin,
                       approval_group_ids=set(groups))


@pytest.fixture
def world(app, client, seed_workflow_data):
    wt = seed_supply(seed_workflow_data)
    fnb = seed_approval_group(wt, "FNB")
    ops = seed_approval_group(wt, "OPS")
    water = seed_item(seed_category(approval_group=fnb, code="FOOD"), name="Bottled Water")
    cords = seed_item(seed_category(approval_group=ops, code="POWER"), name="Extension Cords")
    return {
        "wt": wt, "fnb": fnb, "ops": ops, "water": water, "cords": cords,
        "cycle": seed_workflow_data["cycle"], "client": client,
        "data": seed_workflow_data,
        "dept": seed_workflow_data["department"],
        "alpha": _dept("ALPHA"), "bravo": _dept("BRAVO"),
        "admin_ctx": _ctx("test:admin", super_admin=True),
    }


def _sub(world, dept, item, qty, **kw):
    return _submitted(world["client"], world["wt"], world["cycle"], dept, item, qty, **kw)


def _groups(world, item):
    return group_by_department(item_rows(world["cycle"].id, item.id, world["admin_ctx"]))


def test_department_with_two_orders_is_flagged_and_listed_first(app, world):
    _sub(world, world["alpha"], world["water"], 24)
    _sub(world, world["bravo"], world["water"], 24)
    _sub(world, world["bravo"], world["water"], 24)
    with app.test_request_context():
        groups = _groups(world, world["water"])
    assert [g.department_name for g in groups][0] == world["bravo"].name
    assert groups[0].flagged and groups[0].same_qty and groups[0].order_count == 2
    assert not groups[1].flagged


def test_finalized_order_counts_toward_flag(app, world):
    first, _ = _sub(world, world["bravo"], world["water"], 20)
    _sub(world, world["bravo"], world["water"], 24)
    _finalize(first, 20)
    with app.test_request_context():
        groups = _groups(world, world["water"])
    assert groups[0].flagged
    finalized = next(r for r in groups[0].rows if r.state == "finalized")
    assert finalized.status_label.startswith("Finalized: ")


def test_closed_order_and_removed_line_are_not_listed_or_flagged(app, world):
    _sub(world, world["bravo"], world["water"], 24)
    closed, _ = _sub(world, world["bravo"], world["water"], 24)
    closed.supply_order_detail.closed_at = datetime.now(timezone.utc)
    _, first = _sub(world, world["alpha"], world["water"], 24)
    second = add_line(first.work_item, world["water"], quantity=5)
    second.supply_detail.removed_at = datetime.now(timezone.utc)
    db.session.commit()
    with app.test_request_context():
        rows = item_rows(world["cycle"].id, world["water"].id, world["admin_ctx"])
        groups = group_by_department(rows)
    assert len(rows) == 2
    assert not any(g.flagged for g in groups)


def test_totals_mix_final_and_reviewer_quantities(app, world):
    finalized, _ = _sub(world, world["alpha"], world["water"], 20)
    _finalize(finalized, 20)
    _, approved = _sub(world, world["bravo"], world["water"], 24)
    _group_review(approved, "APPROVED", reviewed=10)
    _sub(world, world["dept"], world["water"], 24)
    scope = reviewer_scope(world["admin_ctx"], world["wt"])
    with app.test_request_context():
        rows = item_rows(world["cycle"].id, world["water"].id, world["admin_ctx"])
        groups = group_by_department(rows)
    t = item_totals(rows, groups, scope)
    assert (t.requested, t.approved, t.finalized_lines, t.waiting) == (68, 30, 1, 1)


def test_reviewer_scope_by_role(app, world):
    wt, fnb = world["wt"], world["fnb"]
    sa = reviewer_scope(world["admin_ctx"], wt)
    assert (sa.item_group_ids, sa.waiting_group_ids, sa.waiting_label) == (
        None, None, "Waiting on you")

    db.session.add(User(id="test:sadmin", email="s@test.local", display_name="SA", is_active=True))
    db.session.flush()
    db.session.add(UserRole(user_id="test:sadmin", role_code=ROLE_WORKTYPE_ADMIN,
                            work_type_id=wt.id))
    db.session.commit()
    with_groups = reviewer_scope(_ctx("test:sadmin", groups=[fnb.id]), wt)
    assert (with_groups.item_group_ids, with_groups.waiting_group_ids,
            with_groups.waiting_label) == (None, frozenset({fnb.id}), "Waiting on you")
    no_groups = reviewer_scope(_ctx("test:sadmin"), wt)
    assert (no_groups.item_group_ids, no_groups.waiting_group_ids,
            no_groups.waiting_label) == (None, None, "Waiting on review group")

    member = reviewer_scope(_ctx("test:reviewer", groups=[fnb.id]), wt)
    assert (member.item_group_ids, member.waiting_group_ids, member.waiting_label) == (
        frozenset({fnb.id}), frozenset({fnb.id}), "Waiting on you")


def test_item_options_for_group_member_lists_only_routed_items(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, world["alpha"], world["cords"], 5)
    scope = reviewer_scope(_ctx("test:reviewer", groups=[world["fnb"].id]), world["wt"])
    assert [o.item_id for o in item_options(world["cycle"].id, scope)] == [world["water"].id]
    admin_scope = reviewer_scope(world["admin_ctx"], world["wt"])
    assert {o.item_id for o in item_options(world["cycle"].id, admin_scope)} == {
        world["water"].id, world["cords"].id}


def test_item_options_labels(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, world["bravo"], world["water"], 5)
    _, decided_line = _sub(world, world["alpha"], world["cords"], 5)
    _group_review(decided_line, "APPROVED", reviewed=5)
    scope = reviewer_scope(world["admin_ctx"], world["wt"])
    options = {o.item_id: o for o in item_options(world["cycle"].id, scope)}
    assert options[world["water"].id].label == "Bottled Water (2 waiting)"
    assert options[world["cords"].id].label.endswith("(all decided)")
    assert options[world["water"].id].lines == 2


def test_pick_default_and_next_waiting():
    def opt(i, waiting):
        return ItemOption(item_id=i, item_name=f"i{i}", category_name="c",
                          waiting=waiting, lines=waiting)

    assert pick_default_item([]) is None
    assert pick_default_item([opt(1, 0), opt(2, 0)]).item_id == 1
    assert pick_default_item([opt(1, 2), opt(2, 5), opt(3, 5)]).item_id == 2

    options = [opt(1, 3), opt(2, 0), opt(3, 4)]
    assert next_waiting_item(options, 1).item_id == 3
    assert next_waiting_item(options, 3).item_id == 1
    assert next_waiting_item([opt(1, 3), opt(2, 0)], 1) is None
    assert next_waiting_item([], 1) is None


def test_draft_line_count(app, world):
    _sub(world, world["alpha"], world["water"], 5, submit=False)
    _sub(world, world["bravo"], world["water"], 5, submit=False)
    _sub(world, world["bravo"], world["water"], 5)
    assert draft_line_count(world["cycle"].id, world["water"].id) == 2
    assert draft_line_count(world["cycle"].id, world["cords"].id) == 0


URL = "/admin/supply/review-by-item"


def _get(world, user, item=None, **params):
    login(world["client"], user)
    if item is not None:
        params["item"] = item.id
    return world["client"].get(URL, query_string=params)


def _supply_admin(world, user_id="test:sadmin2"):
    db.session.add(User(id=user_id, email=f"{user_id}@test.local",
                        display_name="SA2", is_active=True))
    db.session.flush()
    db.session.add(UserRole(user_id=user_id, role_code=ROLE_WORKTYPE_ADMIN,
                            work_type_id=world["wt"].id))
    db.session.commit()
    return user_id


def test_outsider_gets_403(app, world):
    db.session.add(User(id="test:outsider", email="o@test.local",
                        display_name="Out", is_active=True))
    db.session.commit()
    assert _get(world, "test:outsider").status_code == 403


def test_group_member_sees_controls_on_own_group_lines_only(app, world):
    _, mine = _sub(world, world["alpha"], world["cords"], 5)
    _sub(world, world["bravo"], world["cords"], 5)
    mine.supply_detail.routed_approval_group_id = world["fnb"].id
    db.session.commit()
    seed_reviewer(world["data"], world["fnb"])
    body = _get(world, "test:reviewer", world["cords"]).data
    assert body.count(b'data-action="approve"') == 1
    assert b"Waiting on review group" in body


def test_waiting_tile_counts_own_group_only(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _, other = _sub(world, world["bravo"], world["water"], 5)
    other.supply_detail.routed_approval_group_id = world["ops"].id
    db.session.commit()
    seed_reviewer(world["data"], world["fnb"])
    body = _get(world, "test:reviewer", world["water"]).data.decode()
    tile = re.search(r'id="tile-waiting"[^>]*>\s*(\d+)\s*<', body)
    assert tile.group(1) == "1"
    assert body.count('data-waiting="1"') == 1 and body.count('data-waiting="0"') == 1
    admin_body = _get(world, "test:admin", world["water"]).data.decode()
    assert re.search(r'id="tile-waiting"[^>]*>\s*2\s*<', admin_body)


def test_supply_admin_without_group_is_read_only(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    user = _supply_admin(world)
    body = _get(world, user, world["water"]).data
    assert b'data-action="approve"' not in body
    assert b"Waiting on review group" in body


def test_finalized_order_never_shows_controls(app, world):
    work_item, _ = _sub(world, world["alpha"], world["water"], 5)
    work_item.status = "FINALIZED"
    db.session.commit()
    body = _get(world, "test:admin", world["water"]).data
    assert b"Finalized: " in body
    assert b'data-action="approve"' not in body


@pytest.mark.parametrize("raw", ["999999", "abc", "unlisted"])
def test_bad_item_param_falls_back_to_default(app, world, raw):
    _sub(world, world["alpha"], world["water"], 5)
    param = world["cords"].id if raw == "unlisted" else raw
    login(world["client"], "test:admin")
    resp = world["client"].get(URL, query_string={"item": param})
    assert resp.status_code == 200
    assert b"Bottled Water" in resp.data


def test_empty_list_shows_empty_state(app, world):
    seed_reviewer(world["data"], world["fnb"])
    body = _get(world, "test:reviewer").data
    assert b"Nothing is routed to your review groups for this event." in body


def test_row_carries_line_url_and_undo_return(app, world):
    wi, _ = _sub(world, world["alpha"], world["water"], 5)
    body = _get(world, "test:admin", world["water"]).data
    cycle, dept = world["cycle"], world["alpha"]
    assert (f'data-line-url="/{cycle.code}/{dept.code}/supply/item/'
            f'{wi.public_id}/line/1"').encode() in body
    assert b'data-undo-return="review_by_item"' in body


def test_flagged_department_renders_flag_text(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, world["alpha"], world["water"], 5)
    body = _get(world, "test:admin", world["water"]).data
    assert b"Same item on 2 orders, same qty" in body


def test_draft_note_shown_when_drafts_exist(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, world["bravo"], world["water"], 5, submit=False)
    body = _get(world, "test:admin", world["water"]).data
    assert b"1 more line is on a draft order and not listed." in body


def test_decided_row_offers_undo_to_reopen_url(app, world):
    wi, line = _sub(world, world["alpha"], world["water"], 5)
    _group_review(line, "APPROVED", reviewed=5)
    body = _get(world, "test:admin", world["water"]).data
    assert f'action="/{world["cycle"].code}/ALPHA/supply/item/{wi.public_id}/line/1/reopen"'.encode() in body
    assert b'name="return_to" value="review_by_item"' in body


def test_row_links_order_and_shows_confidence_without_status_column(app, world):
    wi, _ = _sub(world, world["alpha"], world["water"], 5)
    body = _get(world, "test:admin", world["water"]).data.decode()
    href = f'/{world["cycle"].code}/ALPHA/supply/order/{wi.public_id}'
    assert f'<a href="{href}">{wi.public_id}</a>' in body
    assert "I know for sure" in body
    assert "<th>Status</th>" not in body
    assert "Bottled Water" in body and "FOOD Supplies" in body


def _nav_count(world, user):
    login(world["client"], user)
    return world["client"].get("/").data.count(b"Review by Item")


def test_nav_link_for_group_member(app, world):
    seed_reviewer(world["data"], world["fnb"])
    assert _nav_count(world, "test:reviewer") == 1


def test_nav_link_for_supply_admin(app, world):
    assert _nav_count(world, _supply_admin(world)) == 1


def test_nav_link_once_for_admin_who_is_also_group_member(app, world):
    user = _supply_admin(world)
    db.session.add(UserRole(user_id=user, role_code="APPROVER",
                            approval_group_id=world["fnb"].id))
    db.session.commit()
    login(world["client"], user)
    html = world["client"].get("/").data.decode()
    assert html.count("Review by Item") == 1
    review = html.index('top-nav-menu-label">Review<')
    assert review < html.index("Review by Item") < html.index("Supply Orders")


def test_no_nav_link_for_outsider(app, world):
    db.session.add(User(id="test:outsider", email="o@test.local",
                        display_name="Out", is_active=True))
    db.session.commit()
    assert _nav_count(world, "test:outsider") == 0


def test_item_report_links_to_review_page(app, world):
    login(world["client"], "test:admin")
    code = world["cycle"].code
    html = world["client"].get(
        f"/admin/supply/reports/item/{world['water'].id}?event={code}").data.decode()
    href = f"{URL}?event={code}&amp;item={world['water'].id}"
    assert f'href="{href}"' in html
    assert "Review by Item" in html


def test_quick_review_item_links_to_review_page(app, world):
    wi, _ = _sub(world, world["dept"], world["water"], 5)
    login(world["client"], "test:admin")
    code = world["cycle"].code
    html = world["client"].get(
        f"/{code}/{world['dept'].code}/supply/item/{wi.public_id}/quick-review").data.decode()
    href = f"{URL}?event={code}&amp;item={world['water'].id}"
    assert re.search(
        rf'<a href="{re.escape(href)}"[^>]*>\s*<strong class="line-item-name"[^>]*>Bottled Water</strong>',
        html)


def _actions_cell(body, line_url):
    """Return the Actions cell text of the row whose data-line-url is `line_url`."""
    match = re.search(
        rf'data-line-url="{re.escape(line_url)}".*?<td class="line-actions[^"]*"[^>]*>(.*?)</td>',
        body, re.S)
    assert match, f"row {line_url} not found"
    return match.group(1)


def _line_url(world, dept, work_item, line):
    return (f"/{world['cycle'].code}/{dept.code}/supply/item/"
            f"{work_item.public_id}/line/{line.line_number}")


def _admin_reject_over_pending_group(line):
    """Record an admin rejection while the group review stays PENDING, as a reopen leaves it."""
    db.session.add(WorkLineReview(
        work_line_id=line.id, stage=REVIEW_STAGE_ADMIN_FINAL,
        status="REJECTED", created_by_user_id="test:admin"))
    line.supply_detail.quantity_approved = 0
    db.session.commit()


def _add_at_finalize(app, work_item, item, qty):
    from app.routes.work.supply.admin_lines import admin_add_line
    with app.test_request_context():
        line = admin_add_line(work_item, item, qty, None, _ctx("test:admin", super_admin=True),
                              at_finalize=True)
    db.session.commit()
    return line


def _waiting_option(body, item):
    match = re.search(
        rf'<option value="{item.id}"[^>]*>{re.escape(item.item_name)} \((\d+) waiting\)</option>',
        body)
    return int(match.group(1)) if match else 0


def _tile_waiting(body):
    return int(re.search(r'id="tile-waiting"[^>]*>\s*(\d+)\s*<', body).group(1))


def test_line_added_at_finalize_reads_admin_label(app, world):
    wi, _ = _sub(world, world["alpha"], world["water"], 5)
    added = _add_at_finalize(app, wi, world["water"], 4)
    body = _get(world, "test:admin", world["water"]).data.decode()
    cell = _actions_cell(body, _line_url(world, world["alpha"], wi, added))
    assert "Admin: Approved 4 of 4" in cell
    assert "None" not in cell and "/reopen" not in cell


def test_admin_rejection_over_pending_group_review_reads_admin_label(app, world):
    wi, line = _sub(world, world["alpha"], world["water"], 10)
    _admin_reject_over_pending_group(line)
    body = _get(world, "test:admin", world["water"]).data.decode()
    cell = _actions_cell(body, _line_url(world, world["alpha"], wi, line))
    assert "Admin: Not approved" in cell
    assert 'data-action="approve"' not in cell and "/reopen" not in cell
    assert _tile_waiting(body) == 0


def test_dropdown_waiting_count_matches_tile(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    added_to, _ = _sub(world, world["bravo"], world["water"], 5)
    _add_at_finalize(app, added_to, world["water"], 3)
    _, rejected = _sub(world, world["dept"], world["water"], 5)
    _admin_reject_over_pending_group(rejected)
    seed_reviewer(world["data"], world["fnb"])
    for user in ("test:admin", "test:reviewer"):
        body = _get(world, user, world["water"]).data.decode()
        assert _waiting_option(body, world["water"]) == _tile_waiting(body) == 2, user


def test_unrouted_item_with_lines_opens_for_group_member(app, world):
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, world["alpha"], world["cords"], 7)
    seed_reviewer(world["data"], world["fnb"])
    body = _get(world, "test:reviewer", world["cords"]).data.decode()
    assert re.search(
        rf'<option value="{world["cords"].id}" selected>'
        r'Extension Cords \(not routed to your groups\)</option>', body)
    assert "<h1" in body and "Extension Cords</h1>" in body
    assert 'data-action="approve"' not in body
    assert "Waiting on review group" in body
    assert "no submitted orders" not in body


@pytest.mark.parametrize("raw", ["999999", "abc", "unlisted"])
def test_bad_item_param_flashes_the_item_shown(app, world, raw):
    _sub(world, world["alpha"], world["water"], 5)
    param = world["cords"].id if raw == "unlisted" else raw
    login(world["client"], "test:admin")
    body = world["client"].get(URL, query_string={"item": param}).data.decode()
    assert "That item has no submitted orders in" in body
    assert "showing Bottled Water." in body


def test_supply_admin_without_group_sees_no_undo(app, world):
    wi, line = _sub(world, world["alpha"], world["water"], 5)
    _group_review(line, "APPROVED", reviewed=5)
    user = _supply_admin(world)
    body = _get(world, user, world["water"]).data.decode()
    cell = _actions_cell(body, _line_url(world, world["alpha"], wi, line))
    assert "Approved 5 of 5" in cell
    assert "Undo" not in cell and '/reopen"' not in body


def test_same_name_departments_stay_apart(app, world):
    twin = Department(code="TWIN", name=world["alpha"].name, is_active=True)
    db.session.add(twin)
    db.session.commit()
    _sub(world, world["alpha"], world["water"], 5)
    _sub(world, twin, world["water"], 5)
    scope = reviewer_scope(world["admin_ctx"], world["wt"])
    with app.test_request_context():
        rows = item_rows(world["cycle"].id, world["water"].id, world["admin_ctx"])
        groups = group_by_department(rows)
    assert len(groups) == 2 and not any(g.flagged for g in groups)
    totals = item_totals(rows, groups, scope)
    assert (totals.departments, totals.flagged_departments) == (2, 0)


def test_finalized_labels(app, world):
    approved, _ = _sub(world, world["alpha"], world["water"], 10)
    _finalize(approved, 6)
    cut, _ = _sub(world, world["bravo"], world["water"], 4)
    _finalize(cut, 0)
    with app.test_request_context():
        rows = item_rows(world["cycle"].id, world["water"].id, world["admin_ctx"])
    assert sorted(r.status_label for r in rows) == [
        "Finalized: 6 of 10", "Finalized: not approved"]


def test_group_rejection_reads_rejected(app, world):
    wi, line = _sub(world, world["alpha"], world["water"], 5)
    _group_review(line, "REJECTED")
    body = _get(world, "test:admin", world["water"]).data.decode()
    assert "Rejected" in _actions_cell(body, _line_url(world, world["alpha"], wi, line))


def test_kicked_back_line_waits_on_requester_without_controls(app, world):
    wi, line = _sub(world, world["alpha"], world["water"], 5)
    _group_review(line, "NEEDS_INFO")
    body = _get(world, "test:admin", world["water"]).data.decode()
    cell = _actions_cell(body, _line_url(world, world["alpha"], wi, line))
    assert "Waiting on requester" in cell
    assert "data-action=" not in cell and "/reopen" not in cell
