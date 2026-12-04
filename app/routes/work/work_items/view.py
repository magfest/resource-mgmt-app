"""
Work item view routes - detail view, comments, quick review.
"""
from flask import render_template, redirect, url_for, request, flash

from app import db
from app.models import (
    WorkItemComment,
    WorkItemAuditEvent,
    WORK_ITEM_STATUS_DRAFT,
    WORK_ITEM_STATUS_AWAITING_DISPATCH,
    WORK_ITEM_STATUS_SUBMITTED,
    WORK_ITEM_STATUS_FINALIZED,
    COMMENT_VISIBILITY_ADMIN,
    COMMENT_VISIBILITY_PUBLIC,
    AUDIT_EVENT_VIEW,
)
from app.line_details import (
    get_line_amount_cents,
    get_line_detail,
    get_line_routing_approval_group,
)
from app.routes import get_user_ctx
from .. import work_bp
from ..helpers import (
    require_work_item_view,
    compute_work_item_totals,
    compute_line_status_summary,
    format_currency,
    friendly_status,
    get_comment_visibility,
    is_checked_out,
    _is_approver_for_work_item,
    filter_lines_for_user,
    get_kicked_back_lines_summary,
    build_line_approval_notes,
    get_unified_audit_events,
)
from app.routes.admin_final.helpers import (
    can_finalize_work_item,
    get_finalization_summary,
)
from .common import get_work_item_by_public_id
from app.routes.approvals.helpers import can_decide_line, can_reopen_line
from app.routes.work.helpers.checkout import STAFF_READ_WORK_TYPES, is_work_type_staffer
from app.routes.work.helpers.review_state import is_group_final, uses_review_sessions


# ============================================================
# Work Item Detail/View Routes
# ============================================================

@work_bp.get("/<event>/<dept>/<work_type_slug>/item/<public_id>")
@work_bp.get("/<event>/<dept>/budget/item/<public_id>")
def work_item_detail(event: str, dept: str, public_id: str, work_type_slug: str = "budget"):
    """
    View a work item and its lines.
    """
    work_item, ctx = get_work_item_by_public_id(event, dept, public_id, work_type_slug)
    perms = require_work_item_view(work_item, ctx)
    user_ctx = get_user_ctx()

    # Log view for non-draft items when viewed by someone other than the requester
    is_requester = work_item.created_by_user_id == user_ctx.user_id
    if work_item.status != WORK_ITEM_STATUS_DRAFT and not is_requester:
        view_event = WorkItemAuditEvent(
            work_item_id=work_item.id,
            event_type=AUDIT_EVENT_VIEW,
            created_by_user_id=user_ctx.user_id,
        )
        db.session.add(view_event)
        db.session.commit()

    # Compute totals (from ALL lines for context)
    totals = compute_work_item_totals(work_item)

    # Single source of truth for the board-release hold. compute_line_status_summary
    # already scopes this on WorkTypeConfig.uses_board_release; the template must
    # read that result rather than re-deriving the condition on its own.
    is_pending_board_approval = (
        compute_line_status_summary(work_item).effective_status == "PENDING_BOARD_APPROVAL"
    )

    # Check if user is a department member (requester/dept member should see all lines)
    # This is different from perms.can_view which includes reviewer access
    has_dept_membership = (
        work_item.created_by_user_id == user_ctx.user_id or
        (ctx.membership and ctx.membership.can_view_work_type(ctx.work_type.id)) or
        (ctx.division_membership and ctx.division_membership.can_view_work_type(ctx.work_type.id))
    )

    # Get all lines and filter for display based on user access
    all_lines = list(work_item.lines)
    lines, lines_filtered = filter_lines_for_user(
        all_lines,
        user_ctx,
        is_worktype_admin=perms.is_worktype_admin,
        has_edit_access=has_dept_membership,  # Dept members/requesters see all lines
    )
    total_lines_count = len(all_lines)

    # Per-group subtotal breakdown over the (already filtered) visible lines.
    from app.routes.work.helpers.computations import compute_group_subtotals
    from app.models import ApprovalGroup

    routed_ids = {
        line.budget_detail.routed_approval_group_id
        for line in lines
        if line.budget_detail and line.budget_detail.routed_approval_group_id
    }
    groups_by_id = {}
    if routed_ids:
        for ag in ApprovalGroup.query.filter(ApprovalGroup.id.in_(routed_ids)).all():
            groups_by_id[ag.id] = ag
    group_names = {gid: ag.name for gid, ag in groups_by_id.items()}

    group_subtotals = compute_group_subtotals(lines, group_names)
    distinct_group_count = sum(1 for g in group_subtotals if g.group_id is not None)
    show_group_breakdown = distinct_group_count > 0 and (
        lines_filtered or distinct_group_count >= 2
    )
    visible_requested_cents = sum(g.requested_cents for g in group_subtotals)
    visible_approved_cents = sum(g.approved_cents for g in group_subtotals)

    # Get kicked-back lines (NEEDS_INFO or NEEDS_ADJUSTMENT) with their review notes
    kicked_back_lines = get_kicked_back_lines_summary(lines)

    # Decision notes take over the Review Group column once the item is
    # FINALIZED, so the queries are worth paying for only from then on.
    # FINALIZED is the persisted status for a board-held budget too, which is
    # the state departments spend the longest looking at.
    line_approval_notes = (
        build_line_approval_notes(lines)
        if work_item.status == WORK_ITEM_STATUS_FINALIZED
        else {}
    )

    # Check if can finalize (for admins - allowed from AWAITING_DISPATCH or SUBMITTED)
    can_finalize = False
    finalization_summary = None
    if perms.is_worktype_admin and work_item.status in (WORK_ITEM_STATUS_AWAITING_DISPATCH, WORK_ITEM_STATUS_SUBMITTED):
        can_finalize, _ = can_finalize_work_item(work_item)
        finalization_summary = get_finalization_summary(work_item)

    # Filter comments for non-admins
    comments = list(work_item.comments)
    if not perms.is_worktype_admin:
        comments = [c for c in comments if c.visibility != COMMENT_VISIBILITY_ADMIN]

    # Check if user can add comments (admin OR reviewer for any line)
    is_approver_for_item = _is_approver_for_work_item(work_item, user_ctx)
    can_add_comment = perms.is_worktype_admin or is_approver_for_item

    # Fetch audit events for budget admins (super admin or worktype admin)
    can_view_audit = user_ctx.is_super_admin or perms.is_worktype_admin
    audit_events = get_unified_audit_events(work_item) if can_view_audit else []

    return render_template(
        "budget/work_item_detail.html",
        ctx=ctx,
        perms=perms,
        work_item=work_item,
        lines=lines,
        totals=totals,
        is_pending_board_approval=is_pending_board_approval,
        total_lines_count=total_lines_count,
        lines_filtered=lines_filtered,
        group_subtotals=group_subtotals,
        groups_by_id=groups_by_id,
        show_group_breakdown=show_group_breakdown,
        visible_requested_cents=visible_requested_cents,
        visible_approved_cents=visible_approved_cents,
        format_currency=format_currency,
        friendly_status=friendly_status,
        kicked_back_lines=kicked_back_lines,
        line_approval_notes=line_approval_notes,
        can_finalize=can_finalize,
        finalization_summary=finalization_summary,
        filtered_comments=comments,
        can_add_comment=can_add_comment,
        audit_events=audit_events,
        can_view_audit=can_view_audit,
        user_ctx=user_ctx,
    )


@work_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/comment")
@work_bp.post("/<event>/<dept>/budget/item/<public_id>/comment")
def work_item_comment(event: str, dept: str, public_id: str, work_type_slug: str = "budget"):
    """Add a standalone comment to a work item."""
    user_ctx = get_user_ctx()
    work_item, ctx = get_work_item_by_public_id(event, dept, public_id, work_type_slug)
    perms = require_work_item_view(work_item, ctx)

    # Get return URL (for redirecting back to edit page if that's where they came from)
    from app.routes.admin.helpers import safe_redirect_url
    return_to = safe_redirect_url(request.form.get("return_to"), fallback="")
    default_redirect = url_for("work.work_item_detail", event=event, dept=dept,
                               public_id=public_id)

    # Permission check: must be admin OR approver OR can edit (requester)
    is_approver_for_item = _is_approver_for_work_item(work_item, user_ctx)
    can_comment = perms.is_worktype_admin or is_approver_for_item or perms.can_edit
    if not can_comment:
        flash("You do not have permission to comment on this request.", "error")
        return redirect(return_to or default_redirect)

    comment_raw = (request.form.get("comment") or "").replace("\r\n", "\n").replace("\r", "\n")
    from app.routes.admin.helpers import MAX_FREEFORM_TEXT_LENGTH
    if len(comment_raw) > MAX_FREEFORM_TEXT_LENGTH:
        flash(f"Note is too long (max {MAX_FREEFORM_TEXT_LENGTH:,} characters).", "error")
        return redirect(return_to or url_for(
            "work.work_item_edit", event=event, dept=dept,
            public_id=public_id, tab="notes",
        ))
    comment_text = comment_raw.strip()
    if not comment_text:
        flash("Comment text is required.", "error")
        return redirect(return_to or default_redirect)

    visibility = get_comment_visibility(request.form, user_ctx.is_super_admin)
    comment = WorkItemComment(
        work_item_id=work_item.id,
        visibility=visibility,
        body=comment_text,
        created_by_user_id=user_ctx.user_id,
    )
    db.session.add(comment)
    db.session.flush()  # populate comment.id for the audit snapshot

    db.session.add(WorkItemAuditEvent(
        work_item_id=work_item.id,
        event_type="COMMENT_ADDED",
        new_value=comment_text,
        snapshot={"comment_id": comment.id, "visibility": visibility},
        created_by_user_id=user_ctx.user_id,
    ))
    db.session.commit()

    flash("Comment added.", "success")
    # If returning to the edit page, keep the notes tab active
    if return_to and "edit" in return_to:
        return redirect(url_for(
            "work.work_item_edit",
            event=event,
            dept=dept,
            public_id=public_id,
            tab="notes"
        ))
    return redirect(return_to or default_redirect)


# ============================================================
# Quick Review Route
# ============================================================

@work_bp.get("/<event>/<dept>/<work_type_slug>/item/<public_id>/quick-review")
@work_bp.get("/<event>/<dept>/budget/item/<public_id>/quick-review")
def quick_review(event: str, dept: str, public_id: str, work_type_slug: str = "budget"):
    """
    Quick review page - shows all lines with inline action buttons.
    Designed for rapid review without navigating into each line.
    """
    user_ctx = get_user_ctx()
    work_item, ctx = get_work_item_by_public_id(event, dept, public_id, work_type_slug)
    perms = require_work_item_view(work_item, ctx)

    staffer = is_work_type_staffer(user_ctx, work_item.portfolio.work_type)

    # Must be a reviewer or admin to use quick review. A staffer in a group
    # with no line on this order can read it but not decide anything.
    if not (perms.is_worktype_admin or staffer
            or _is_approver_for_work_item(work_item, user_ctx)):
        flash("You don't have permission to review this request.", "error")
        return redirect(url_for(
            "work.work_item_detail",
            event=event,
            dept=dept,
            public_id=public_id
        ))

    # Get checkout info
    checked_out = is_checked_out(work_item)
    has_checkout = work_item.checked_out_by_user_id == user_ctx.user_id
    can_checkout = perms.can_checkout

    # Filter lines for approval group users
    all_lines = list(work_item.lines)
    # On group-final work types an admin can decide every line, so they see
    # every line. Elsewhere only super admins skip the group filter. Staff-read
    # work types also show every line to any of their group members, and to
    # their work-type admins, who would otherwise see only routed lines.
    sees_all_lines = (
        (perms.is_worktype_admin if is_group_final(work_item) else user_ctx.is_super_admin)
        or staffer
        or (perms.is_worktype_admin
            and work_item.portfolio.work_type.code in STAFF_READ_WORK_TYPES)
    )
    visible_lines, lines_filtered = filter_lines_for_user(
        all_lines,
        user_ctx,
        is_worktype_admin=sees_all_lines,
        has_edit_access=False,  # Quick review is for reviewers only
    )
    total_lines_count = len(all_lines)

    # Batch load reviews for all visible lines (avoids N+1 queries)
    from app.routes.admin_final.helpers import batch_load_reviews_by_line
    from app.routes.work.supply.line_state import reviewer_quantity_label
    visible_line_ids = [line.id for line in visible_lines]
    reviews_by_line = batch_load_reviews_by_line(visible_line_ids)

    # Build line data only for visible lines
    lines_data = []
    summary = {"pending": 0, "approved": 0, "kicked_back": 0, "rejected": 0}

    for line in visible_lines:
        # Polymorphic detail access — BUDGET lines get budget_detail,
        # TechOps lines get techops_detail, etc. Templates per worktype
        # know how to render their own detail shape.
        detail = get_line_detail(line)
        # Get approval group review from batch-loaded data
        review = reviews_by_line.get(line.id, {}).get('ag')
        total_cents = get_line_amount_cents(line)

        # Update summary
        status = line.status.upper() if line.status else "PENDING"
        if status == "PENDING":
            summary["pending"] += 1
        elif status in ("APPROVED", "APPROVED_NEEDS_REVIEW"):
            # Flagged AG recommendations are a positive tally too; fold
            # them into "approved" so they aren't undercounted pre-finalize.
            summary["approved"] += 1
        elif status in ("NEEDS_INFO", "NEEDS_ADJUSTMENT"):
            summary["kicked_back"] += 1
        elif status == "REJECTED":
            summary["rejected"] += 1

        lines_data.append({
            "line": line,
            "detail": detail,
            "review": review,
            "total_cents": total_cents,
            # Routed approval group for the per-line "Review Group" pill.
            # Polymorphic accessor, so this is safe for any worktype whose
            # quick_review template chooses to render it.
            "group": get_line_routing_approval_group(line),
            "can_decide": can_decide_line(line, user_ctx),
            "can_reopen": can_reopen_line(line, user_ctx),
            # Supply only: "Approved 4 of 10" on decided rows.
            "status_label": (reviewer_quantity_label(detail, review)
                             if work_type_slug == "supply" else None),
        })

    # Pick the per-worktype template (same pattern as line_review).
    template_name = f"{work_type_slug}/quick_review.html"

    # TechOps-only: the line's space, matching what the requester saw, and
    # whether the item's own department still holds it. Local import for
    # the same circular-import reason as approvals/reviews.py.
    space_facts = {}
    phone_line_not_chosen = None
    if work_type_slug == "techops":
        from app.routes.work.techops.preview import PHONE_LINE_NOT_CHOSEN
        from app.routes.work.techops.spaces import review_space_facts
        space_facts = review_space_facts(work_item, ctx.department.id, ctx.event_cycle)
        phone_line_not_chosen = PHONE_LINE_NOT_CHOSEN

    return render_template(
        template_name,
        ctx=ctx,
        perms=perms,
        user_ctx=user_ctx,
        work_item=work_item,
        lines=lines_data,
        total_lines_count=total_lines_count,
        lines_filtered=lines_filtered,
        summary=summary,
        is_checked_out=checked_out,
        has_checkout=has_checkout,
        uses_sessions=uses_review_sessions(work_item),
        can_checkout=can_checkout,
        format_currency=format_currency,
        friendly_status=friendly_status,
        space_facts=space_facts,
        phone_line_not_chosen=phone_line_not_chosen,
    )
