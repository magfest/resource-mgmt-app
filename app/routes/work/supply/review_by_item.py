"""Data layer for the Supply review-by-item page.

The page lists one item's lines across departments so a reviewer can compare
duplicate orders side by side. This module only reads; decisions go through the
approvals routes. Closed orders, removed lines and archived orders never appear.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from flask import render_template, request, url_for
from sqlalchemy import case, func, select

from app import db
from app.routes import get_user_ctx
from app.models import (
    ApprovalGroup,
    Department,
    EventCycle,
    SupplyCategory,
    SupplyItem,
    SupplyOrderLineDetail,
    WorkItem,
    WorkLine,
    WorkLineReview,
    REVIEW_STAGE_APPROVAL_GROUP,
    REVIEW_STATUS_PENDING,
    REVIEW_STATUS_REJECTED,
    WORK_ITEM_STATUS_DRAFT,
    WORK_ITEM_STATUS_FINALIZED,
    WORK_ITEM_STATUS_SUBMITTED,
)
from app.routes.approvals.helpers import can_decide_line, can_reopen_line
from app.routes.work.helpers.review_state import (
    AWAITING_REQUESTER,
    AWAITING_REVIEWER_GROUP,
    get_line_review_state,
)
from .line_state import final_quantity_label, reviewer_quantity_label
from .. import work_bp
from .reports import (
    _require_report_reader,
    _resolve_event,
    _supply_event_options,
    live_supply_lines,
    reviewer_quantity,
)

_LISTED = [WORK_ITEM_STATUS_SUBMITTED, WORK_ITEM_STATUS_FINALIZED]

STATE_PENDING = "pending"
STATE_KICKED_BACK = "kicked_back"
STATE_DECIDED = "decided"
STATE_FINALIZED = "finalized"


@dataclass(frozen=True)
class ReviewerScope:
    """Which items a viewer lists and which waiting lines count as theirs.

    None means no restriction. `waiting_label` names whose queue the count is.
    """
    item_group_ids: frozenset[int] | None
    waiting_group_ids: frozenset[int] | None
    waiting_label: str


def reviewer_scope(user_ctx, supply_wt) -> ReviewerScope:
    """Return the viewer's item and waiting scope for the Supply work type."""
    from app.routes.work.helpers.context import is_worktype_admin

    held = set(user_ctx.approval_group_ids or ())
    groups = frozenset(
        db.session.scalars(
            select(ApprovalGroup.id).where(
                ApprovalGroup.id.in_(held),
                ApprovalGroup.work_type_id == supply_wt.id,
                ApprovalGroup.is_active.is_(True),
            )
        ).all()
    ) if held else frozenset()

    if user_ctx.is_super_admin:
        return ReviewerScope(None, None, "Waiting on you")
    if is_worktype_admin(user_ctx, supply_wt.id):
        if groups:
            return ReviewerScope(None, groups, "Waiting on you")
        return ReviewerScope(None, None, "Waiting on review group")
    return ReviewerScope(groups, groups, "Waiting on you")


@dataclass(frozen=True)
class ItemOption:
    item_id: int
    item_name: str
    category_name: str
    waiting: int
    lines: int

    @property
    def label(self) -> str:
        if self.waiting == 0:
            return f"{self.item_name} (all decided)"
        return f"{self.item_name} ({self.waiting} waiting)"


def _is_waiting_clause(scope: ReviewerScope):
    """SQL test for a line on a SUBMITTED order whose group review is open."""
    clauses = [
        WorkItem.status == WORK_ITEM_STATUS_SUBMITTED,
        db.or_(WorkLineReview.status.is_(None),
               WorkLineReview.status == REVIEW_STATUS_PENDING),
    ]
    if scope.waiting_group_ids is not None:
        clauses.append(
            SupplyOrderLineDetail.routed_approval_group_id.in_(scope.waiting_group_ids))
    return db.and_(*clauses)


def item_options(event_cycle_id: int, scope: ReviewerScope) -> list[ItemOption]:
    """List the items the viewer can review, with waiting counts."""
    waiting = func.sum(case((_is_waiting_clause(scope), 1), else_=0))
    query = (
        live_supply_lines(
            event_cycle_id, _LISTED,
            SupplyItem.id, SupplyItem.item_name, SupplyCategory.name,
            waiting, func.count(SupplyOrderLineDetail.work_line_id),
        )
        .outerjoin(WorkLineReview, db.and_(
            WorkLineReview.work_line_id == WorkLine.id,
            WorkLineReview.stage == REVIEW_STAGE_APPROVAL_GROUP))
        .group_by(SupplyItem.id, SupplyItem.item_name, SupplyCategory.name)
        .order_by(SupplyCategory.name, SupplyItem.item_name)
    )
    if scope.item_group_ids is not None:
        routed = func.sum(case(
            (SupplyOrderLineDetail.routed_approval_group_id.in_(scope.item_group_ids), 1),
            else_=0))
        query = query.having(routed > 0)
    return [
        ItemOption(item_id=i, item_name=n, category_name=c,
                   waiting=int(w or 0), lines=int(count))
        for i, n, c, w, count in db.session.execute(query).all()
    ]


@dataclass
class ItemLineRow:
    line: WorkLine
    detail: SupplyOrderLineDetail
    work_item: WorkItem
    department_name: str
    submitted_at: datetime | None
    routed_group_id: int | None
    state: str
    decidable: bool
    can_undo: bool
    status_label: str | None
    line_url: str
    ag_status: str | None = None


def _row_state(work_item: WorkItem, review_state) -> str:
    if work_item.status == WORK_ITEM_STATUS_FINALIZED:
        return STATE_FINALIZED
    if review_state.awaiting == AWAITING_REVIEWER_GROUP:
        return STATE_PENDING
    if review_state.awaiting == AWAITING_REQUESTER:
        return STATE_KICKED_BACK
    return STATE_DECIDED


def _status_label(state: str, detail, ag) -> str | None:
    if state == STATE_FINALIZED:
        return "Finalized: " + (final_quantity_label(detail) or "no quantity set")
    if state == STATE_DECIDED and ag is not None:
        if ag.status == REVIEW_STATUS_REJECTED:
            return reviewer_quantity_label(detail, ag) or "Rejected"
        return reviewer_quantity_label(detail, ag) or "Approved"
    return None


def _line_base_url(line, work_item, dept_code: str, event_code: str) -> str:
    """Return the line URL without its action; callers append /approve, /reopen and so on."""
    review_url = url_for(
        "approvals.line_review", event=event_code, dept=dept_code,
        public_id=work_item.public_id, line_num=line.line_number,
        work_type_slug="supply")
    return review_url.removesuffix("/review")


def item_rows(event_cycle_id: int, item_id: int, user_ctx) -> list[ItemLineRow]:
    """Return every listed line of one item, with state and permitted actions."""
    query = (
        live_supply_lines(
            event_cycle_id, _LISTED,
            WorkLine, SupplyOrderLineDetail, WorkItem,
            Department.name, Department.code, EventCycle.code,
        )
        .where(SupplyItem.id == item_id)
        .order_by(WorkItem.public_id, WorkLine.line_number)
    )
    rows = []
    for line, detail, work_item, dept_name, dept_code, event_code in db.session.execute(query).all():
        review_state = get_line_review_state(line)
        state = _row_state(work_item, review_state)
        ag = review_state.ag
        rows.append(ItemLineRow(
            line=line, detail=detail, work_item=work_item,
            department_name=dept_name, submitted_at=work_item.submitted_at,
            routed_group_id=detail.routed_approval_group_id, state=state,
            decidable=state == STATE_PENDING and can_decide_line(line, user_ctx),
            can_undo=state == STATE_DECIDED and can_reopen_line(line, user_ctx),
            status_label=_status_label(state, detail, ag),
            line_url=_line_base_url(line, work_item, dept_code, event_code),
            ag_status=ag.status if ag is not None else None,
        ))
    return rows


@dataclass(frozen=True)
class DepartmentGroup:
    department_name: str
    rows: list[ItemLineRow]
    flagged: bool
    same_qty: bool
    order_count: int


def _row_order(row: ItemLineRow):
    return (row.submitted_at is None, row.submitted_at or datetime.min,
            row.work_item.public_id)


def group_by_department(rows: list[ItemLineRow]) -> list[DepartmentGroup]:
    """Group rows by department; departments with 2+ orders come first."""
    by_dept: dict[str, list[ItemLineRow]] = {}
    for row in rows:
        by_dept.setdefault(row.department_name, []).append(row)
    groups = []
    for name, members in by_dept.items():
        members = sorted(members, key=_row_order)
        orders = len({r.work_item.id for r in members})
        flagged = orders >= 2
        same_qty = flagged and len({r.detail.quantity_requested for r in members}) == 1
        groups.append(DepartmentGroup(
            department_name=name, rows=members, flagged=flagged,
            same_qty=same_qty, order_count=orders))
    return sorted(groups, key=lambda g: (not g.flagged, g.department_name))


@dataclass(frozen=True)
class ItemTotals:
    requested: int
    departments: int
    orders: int
    approved: int
    finalized_lines: int
    waiting: int
    flagged_departments: int


def counts_as_waiting(row: ItemLineRow, scope: ReviewerScope) -> bool:
    if row.state != STATE_PENDING:
        return False
    return (scope.waiting_group_ids is None
            or row.routed_group_id in scope.waiting_group_ids)


def row_approved(row: ItemLineRow) -> int | None:
    """Return the row's share of "Approved so far", or None when undecided."""
    detail = row.detail
    if row.state == STATE_FINALIZED:
        return detail.quantity_approved or 0
    return reviewer_quantity(
        row.ag_status, detail.quantity_reviewed, detail.quantity_requested)


def item_totals(rows: list[ItemLineRow], groups: list[DepartmentGroup],
                scope: ReviewerScope) -> ItemTotals:
    """Sum one item's rows; `approved` mixes admin-final and reviewer quantities."""
    approved = sum(row_approved(r) or 0 for r in rows)
    return ItemTotals(
        requested=sum(r.detail.quantity_requested for r in rows),
        departments=len(groups),
        orders=len({r.work_item.id for r in rows}),
        approved=approved,
        finalized_lines=sum(1 for r in rows if r.state == STATE_FINALIZED),
        waiting=sum(1 for r in rows if counts_as_waiting(r, scope)),
        flagged_departments=sum(1 for g in groups if g.flagged),
    )


def pick_default_item(options: list[ItemOption]) -> ItemOption | None:
    """Return the option with the most waiting lines; the first wins ties."""
    if not options:
        return None
    best = options[0]
    for option in options[1:]:
        if option.waiting > best.waiting:
            best = option
    return best


def next_waiting_item(options: list[ItemOption], current_item_id: int) -> ItemOption | None:
    """Return the next option with waiting lines after the current one, wrapping."""
    ids = [o.item_id for o in options]
    start = ids.index(current_item_id) if current_item_id in ids else -1
    for step in range(1, len(options) + 1):
        option = options[(start + step) % len(options)]
        if option.item_id != current_item_id and option.waiting > 0:
            return option
    return None


def draft_line_count(event_cycle_id: int, item_id: int) -> int:
    """Count the listable lines on DRAFT orders for one item."""
    query = live_supply_lines(
        event_cycle_id, [WORK_ITEM_STATUS_DRAFT],
        func.count(SupplyOrderLineDetail.work_line_id),
    ).where(SupplyItem.id == item_id)
    return int(db.session.scalar(query) or 0)


@work_bp.get("/admin/supply/review-by-item")
def supply_review_by_item():
    """One item's lines across departments, with decision controls for reviewers."""
    supply_wt = _require_report_reader()
    user_ctx = get_user_ctx()
    cycle, unknown = _resolve_event(supply_wt, (request.args.get("event") or "").strip())
    scope = reviewer_scope(user_ctx, supply_wt)

    options: list[ItemOption] = []
    current = None
    rows: list[ItemLineRow] = []
    if cycle is not None:
        options = item_options(cycle.id, scope)
        wanted = request.args.get("item", type=int)
        current = next((o for o in options if o.item_id == wanted), None) \
            or pick_default_item(options)
    groups: list[DepartmentGroup] = []
    totals = None
    drafts = 0
    next_option = None
    if current is not None:
        rows = item_rows(cycle.id, current.item_id, user_ctx)
        groups = group_by_department(rows)
        totals = item_totals(rows, groups, scope)
        drafts = draft_line_count(cycle.id, current.item_id)
        next_option = next_waiting_item(options, current.item_id)

    return render_template(
        "supply/review_by_item.html",
        cycle=cycle, unknown_event=unknown, event_options=_supply_event_options(supply_wt),
        options=options, current=current,
        item=db.session.get(SupplyItem, current.item_id) if current else None,
        groups=groups, totals=totals, scope=scope, draft_count=drafts,
        next_option=next_option,
        approved_by_line={r.line.id: row_approved(r) for r in rows},
        waiting_by_line={r.line.id: counts_as_waiting(r, scope) for r in rows},
    )
