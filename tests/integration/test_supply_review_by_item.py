"""Data layer for the Supply review-by-item page."""
from datetime import datetime, timezone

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
    add_line, login, seed_approval_group, seed_category, seed_item, seed_supply,
    set_pickup_details,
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
