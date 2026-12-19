"""
Supply order detail view — the requester's cart / order view.

Requester-facing: never surfaces prices or costs — no totals are computed
or passed. format_currency IS passed, but solely for the admin-gated audit
log macro (SUBMIT-event snapshots render a cost via format_currency); the
audit section only renders when can_view_audit is true, so requesters
never see it.
"""
import secrets

from flask import abort, redirect, render_template, url_for
from sqlalchemy.orm import joinedload, selectinload

from app import db
from app.models import (
    SupplyItem,
    SupplyOrderLineDetail,
    WorkItem,
    WorkItemAuditEvent,
    WorkLine,
    AUDIT_EVENT_VIEW,
    REVIEW_STAGE_APPROVAL_GROUP,
    COMMENT_VISIBILITY_ADMIN,
    WORK_ITEM_STATUS_DRAFT,
    WORK_ITEM_STATUS_FINALIZED,
    WORK_ITEM_STATUS_SUBMITTED,
)
from app.inventory.picking import PICK_STATE_WORDS, order_lines, pick_state, printer_lines
from app.models import InvPick
from app.models.constants import REQUEST_KIND_PRIMARY
from app.routes import get_user_ctx
from .. import work_bp
from ..helpers import (
    _is_approver_for_work_item,
    format_currency,
    friendly_status,
    get_portfolio_context,
    get_unified_audit_events,
    require_work_item_view,
)
from app.models.supply import QUANTITY_CONFIDENCE_OPTIONS
from app.routes.work.helpers.checkout import is_work_type_staffer
from .form_utils import PICKUP_TIME_OPTIONS, validate_order_for_submit
from .order import is_line_kickback_editable
from .spaces import order_space_choices


@work_bp.get("/<event>/<dept>/supply/item/<public_id>")
def supply_work_item_detail_redirect(event: str, dept: str, public_id: str):
    """Redirect the generic .../supply/item/<public_id> URL shape to the
    canonical .../supply/order/<public_id> route.

    Registered at the literal /supply/item/... segment, so Flask's URL
    matcher prefers it over BUDGET's generic /<work_type_slug>/item/...
    pattern (mirrors how techops claims its literal item URL at
    techops/view.py:34) -- but unlike TechOps, SUPPLY's canonical detail
    view already lives at a different path (/supply/order/...), so a
    redirect is sufficient instead of rendering here directly. Supply
    reviewer-queue links (approvals/_queue_table.html, approvals/dashboard.html)
    are built via url_for('work.work_item_detail', work_type_slug='supply', ...),
    which resolves to this URL string.
    """
    return redirect(
        url_for("work.supply_order_detail", event=event, dept=dept, public_id=public_id),
        code=302,
    )


@work_bp.get("/<event>/<dept>/supply/order/<public_id>")
def supply_order_detail(event: str, dept: str, public_id: str):
    """View a supply order (the cart/order detail).

    Registered at the literal /supply/order/... segment, so Flask's URL
    matcher prefers it over BUDGET's generic /<work_type_slug>/item/...
    pattern.
    """
    ctx = get_portfolio_context(event, dept, "supply")

    work_item = (
        WorkItem.query
        .filter_by(
            public_id=public_id,
            portfolio_id=ctx.portfolio.id,
            is_archived=False,
        )
        .options(
            selectinload(WorkItem.lines)
                .joinedload(WorkLine.supply_detail)
                .joinedload(SupplyOrderLineDetail.item)
                .joinedload(SupplyItem.category),
            selectinload(WorkItem.comments),
            joinedload(WorkItem.supply_order_detail),
        )
        .first()
    )

    if not work_item:
        abort(404, f"Supply order not found: {public_id}")

    perms = require_work_item_view(work_item, ctx)
    user_ctx = get_user_ctx()

    # Edit widgets (line update/delete, delivery-details form) only render
    # for a DRAFT order and a viewer who can edit it — mirrors catalog.py's
    # own can_edit gate for mutations on this cab.
    can_edit = work_item.status == WORK_ITEM_STATUS_DRAFT and perms.can_edit

    # Log a VIEW event when a non-draft order is opened by someone other
    # than the requester (mirrors the BUDGET/TechOps detail-view pattern).
    is_requester = work_item.created_by_user_id == user_ctx.user_id
    if work_item.status != WORK_ITEM_STATUS_DRAFT and not is_requester:
        db.session.add(WorkItemAuditEvent(
            work_item_id=work_item.id,
            event_type=AUDIT_EVENT_VIEW,
            created_by_user_id=user_ctx.user_id,
        ))
        db.session.commit()

    # Filter admin-only comments away from non-admin viewers
    comments = list(work_item.comments)
    if not perms.is_worktype_admin:
        comments = [c for c in comments if c.visibility != COMMENT_VISIBILITY_ADMIN]

    is_approver_for_item = _is_approver_for_work_item(work_item, user_ctx)
    can_add_comment = perms.is_worktype_admin or is_approver_for_item

    # Any Supply group member may open Quick Review and line review on a
    # submitted order; deciding stays limited to the routed group there.
    is_supply_admin = perms.is_worktype_admin
    can_quick_review = work_item.status == WORK_ITEM_STATUS_SUBMITTED and (
        is_supply_admin or is_work_type_staffer(user_ctx, ctx.work_type)
    )

    can_view_audit = user_ctx.is_super_admin or perms.is_worktype_admin
    audit_events = get_unified_audit_events(work_item) if can_view_audit else []

    lines = sorted(work_item.lines, key=lambda line: line.line_number)

    from app.routes.work.helpers.review_state import uses_review_sessions
    from .line_state import (
        admin_line_notes, final_quantity_label, is_line_removed, is_order_closed,
        reviewer_quantity_label,
    )

    # Admin line edits on the order page send changes back to the review group.
    can_admin_edit_lines = (
        is_supply_admin
        and work_item.status == WORK_ITEM_STATUS_SUBMITTED
        and not is_order_closed(work_item)
    )
    # Under review the label is the group's quantity; once finalized it is the
    # admin's final quantity. A closed order shows none: nothing will be filled.
    quantity_labels = {}
    for line in lines:
        if is_order_closed(work_item) or is_line_removed(line.supply_detail):
            continue
        if work_item.status == WORK_ITEM_STATUS_SUBMITTED:
            ag_review = next(
                (r for r in line.reviews if r.stage == REVIEW_STAGE_APPROVAL_GROUP), None)
            label = reviewer_quantity_label(line.supply_detail, ag_review)
        elif work_item.status == WORK_ITEM_STATUS_FINALIZED:
            label = final_quantity_label(line.supply_detail)
        else:
            label = None
        if label:
            quantity_labels[line.line_number] = label

    # A main order shows the department's approved TechOps printers, which
    # ride with its pickup.
    techops_printers = []
    if work_item.request_kind == REQUEST_KIND_PRIMARY:
        techops_printers = printer_lines(ctx.event_cycle.id, ctx.department.id)
    pickable = (work_item.status == WORK_ITEM_STATUS_FINALIZED
                and not is_order_closed(work_item))
    pick_state_word = None
    if is_supply_admin and pickable:
        pick = InvPick.query.filter_by(work_item_id=work_item.id).first()
        pick_state_word = PICK_STATE_WORDS[pick_state(pick, order_lines(work_item, pick))]

    # The department reads why an admin changed or added a line.
    admin_change_notes, admin_add_notes = admin_line_notes(lines)

    # Kicked-back lines re-open their edit widgets even on a non-DRAFT
    # order. Same predicate as the supply_line_update POST gate (imported
    # from order.py) so the UI and the route gate can't drift apart.
    kickback_editable_line_numbers = {
        line.line_number
        for line in lines
        if is_line_kickback_editable(line, work_item, ctx, user_ctx)
    }

    # Pre-submit validation checklist — only meaningful while still DRAFT
    # (a submitted/finalized order has nothing left to validate).
    submit_errors = (
        validate_order_for_submit(work_item)
        if work_item.status == WORK_ITEM_STATUS_DRAFT
        else []
    )

    return render_template(
        "supply/order_detail.html",
        ctx=ctx,
        perms=perms,
        work_item=work_item,
        order_detail=work_item.supply_order_detail,
        pickup_time_options=PICKUP_TIME_OPTIONS,
        quantity_confidence_options=QUANTITY_CONFIDENCE_OPTIONS,
        space_choices=order_space_choices(work_item) if can_edit else None,
        lines=lines,
        shows_checkout_banner=uses_review_sessions(work_item),
        quantity_labels=quantity_labels,
        admin_change_notes=admin_change_notes,
        admin_add_notes=admin_add_notes,
        can_edit=can_edit,
        can_quick_review=can_quick_review,
        is_supply_admin=is_supply_admin,
        is_closed=is_order_closed(work_item),
        # Only a closed order differs from the stored status; others show as before.
        display_status="CLOSED" if is_order_closed(work_item) else work_item.status,
        can_admin_edit_lines=can_admin_edit_lines,
        techops_printers=techops_printers,
        pick_state_word=pick_state_word,
        can_reprint_kickoff=is_supply_admin and pickable,
        # One page load queues at most one kickoff label; see inventory.picking_reprint.
        page_token=secrets.token_hex(8),
        kickback_editable_line_numbers=kickback_editable_line_numbers,
        submit_errors=submit_errors,
        friendly_status=friendly_status,
        # Admin-chrome only: consumed by the shared audit_log macro for
        # SUBMIT-event snapshots (total_requested_cents). The requester-
        # facing cart never renders currency.
        format_currency=format_currency,
        filtered_comments=comments,
        can_add_comment=can_add_comment,
        audit_events=audit_events,
        can_view_audit=can_view_audit,
        user_ctx=user_ctx,
    )
